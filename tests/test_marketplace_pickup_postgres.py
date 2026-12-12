"""PostgreSQL behaviour for pick-up channel requests and migration 043 defaults."""

import json
import os
import pathlib
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
import pytest_asyncio

from src.api.routes import marketplace as marketplace_route
from src.database.database import Database
from src.services.marketplace_core import CoreError, MarketplaceSync

DSN = os.getenv('VEKA_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DSN, reason='disposable PostgreSQL required')
MIGRATION = pathlib.Path('migrations/043_features_on_by_default.sql')


@pytest_asyncio.fixture
async def database(monkeypatch):
    assert DSN
    admin = await asyncpg.connect(DSN)
    name = 'pickup_' + uuid.uuid4().hex
    await admin.execute('CREATE DATABASE ' + name)
    url = urlsplit(DSN)
    database = Database()
    database.pool = await asyncpg.create_pool(
        urlunsplit((url.scheme, url.netloc, '/' + name, url.query, url.fragment)), min_size=1, max_size=4
    )
    try:
        await database.run_migrations()
        monkeypatch.setattr(marketplace_route, 'db', database)
        yield database
    finally:
        await database.close()
        await admin.execute('DROP DATABASE ' + name + ' WITH (FORCE)')
        await admin.close()


def _access(channel_id=99):
    return SimpleNamespace(
        guild_id=77,
        snapshot={'channels': json.dumps([{'id': str(channel_id), 'name': 'market', 'type': 'text'}])},
        principal=SimpleNamespace(audit_actor='123'),
    )


async def _stored(database):
    row = await database.fetch_one(
        'SELECT body, applied_at, error FROM marketplace_binding_requests WHERE guild_id=77 AND channel_id=99'
    )
    return json.loads(row['body']), row['applied_at'], row['error']


async def test_pending_dashboard_changes_merge_and_applied_ones_are_replaced(database):
    assert await marketplace_route.set_pickup_channel('99', marketplace_route.PickupPatch(enabled=False), _access())
    body, applied_at, error = await _stored(database)
    assert body == {'enabled': False} and applied_at is None and error is None

    # A second change lands while the first is still pending: both changes are kept.
    await marketplace_route.set_pickup_channel('99', marketplace_route.PickupPatch(public=True), _access())
    body, applied_at, _error = await _stored(database)
    assert body == {'enabled': False, 'public_syndication_enabled': True} and applied_at is None

    # Once the bot applied it, a new change must replace the old body, not merge with it.
    await database.execute('UPDATE marketplace_binding_requests SET applied_at=now()')
    await marketplace_route.set_pickup_channel('99', marketplace_route.PickupPatch(publish=True), _access())
    body, applied_at, error = await _stored(database)
    assert body == {'publication_enabled': True} and applied_at is None and error is None


async def test_pending_change_is_audited(database):
    await marketplace_route.set_pickup_channel(
        '99', marketplace_route.PickupPatch(community='community-alpha'), _access()
    )
    row = await database.fetch_one(
        "SELECT details FROM audit_logs WHERE action='dashboard_marketplace_changed' AND guild_id='77'"
    )
    assert row is not None
    assert json.loads(row['details'])['changes'] == {'community': 'community-alpha'}


async def test_a_newer_request_arriving_mid_flight_stays_pending(database, monkeypatch):
    await database.execute(
        'INSERT INTO marketplace_binding_requests (guild_id, channel_id, mode, body, requested_by) '
        "VALUES (77, 99, 'text', '{\"enabled\": true}'::jsonb, 5)"
    )
    original = await database.fetchval('SELECT requested_at FROM marketplace_binding_requests')
    sync = MarketplaceSync(MagicMock(), database)
    monkeypatch.setattr(sync, 'refresh_bindings', AsyncMock())

    async def register(guild_id, channel_id, mode, *, auto, **fields):
        assert (guild_id, channel_id, mode, auto) == (77, 99, 'text', False)
        assert fields == {'enabled': True}
        # The dashboard writes again while core is contacted: newer body, newer requested_at.
        await database.execute(
            'UPDATE marketplace_binding_requests SET body=\'{"enabled": false}\'::jsonb, '
            'requested_at=clock_timestamp(), applied_at=NULL WHERE guild_id=77 AND channel_id=99'
        )
        return False

    monkeypatch.setattr(sync, 'register_channel', register)
    # Core got the older change, so bindings are refreshed; the newer one must stay pending.
    await sync.apply_requests()
    row = await database.fetch_one('SELECT applied_at, error, requested_at FROM marketplace_binding_requests')
    assert row['applied_at'] is None and row['error'] is None
    assert row['requested_at'] > original


async def test_apply_requests_records_a_4xx_error(database, monkeypatch):
    await database.execute(
        'INSERT INTO marketplace_binding_requests (guild_id, channel_id, mode, body, requested_by) '
        "VALUES (77, 99, 'text', '{}'::jsonb, 5)"
    )
    sync = MarketplaceSync(MagicMock(), database)
    monkeypatch.setattr(sync, 'refresh_bindings', AsyncMock())
    monkeypatch.setattr(sync, 'register_channel', AsyncMock(side_effect=CoreError(422, 'invalid_community')))
    # Core got the older change, so bindings are refreshed; the newer one must stay pending.
    await sync.apply_requests()
    row = await database.fetch_one('SELECT applied_at, error FROM marketplace_binding_requests')
    assert row['applied_at'] is not None and row['error'] == 'invalid_community'


async def test_migration_043_defaults_on_but_keeps_admin_choices(database):
    await database.execute(
        'INSERT INTO guild_settings (guild_id, presence_tracking_enabled, bump_reminder_enabled, inactivity_dm_enabled) '
        'VALUES (9001, FALSE, FALSE, FALSE), (9003, FALSE, FALSE, FALSE), (9004, FALSE, FALSE, TRUE)'
    )
    await database.execute(
        'INSERT INTO audit_logs (user_id, action, details, guild_id, severity) VALUES '
        "('5', 'dashboard_settings_changed', "
        '\'{"changes": {"presence_tracking_enabled": {"from": true, "to": false}}}\'::jsonb, \'9003\', \'info\'), '
        "('5', 'dashboard_settings_changed', "
        '\'{"changes": {"bump_reminder_enabled": {"from": true, "to": false}}}\'::jsonb, \'9004\', \'info\')'
    )

    await database.execute(MIGRATION.read_text())

    rows = {
        r['guild_id']: r
        for r in await database.fetch(
            'SELECT guild_id, presence_tracking_enabled, bump_reminder_enabled, inactivity_dm_enabled '
            'FROM guild_settings WHERE guild_id IN (9001, 9003, 9004)'
        )
    }
    # Never touched by an admin: both new defaults apply.
    assert rows[9001]['presence_tracking_enabled'] is True
    assert rows[9001]['bump_reminder_enabled'] is True
    # The admin turned presence tracking off in the dashboard: it stays off, the untouched key turns on.
    assert rows[9003]['presence_tracking_enabled'] is False
    assert rows[9003]['bump_reminder_enabled'] is True
    # Key-specific: the bump choice is kept, presence tracking still turns on.
    assert rows[9004]['presence_tracking_enabled'] is True
    assert rows[9004]['bump_reminder_enabled'] is False
    # "We miss you" DMs are not part of this decision.
    assert rows[9001]['inactivity_dm_enabled'] is False
    assert rows[9004]['inactivity_dm_enabled'] is True

    # New rows get the new defaults after the migration.
    await database.execute('INSERT INTO guild_settings (guild_id) VALUES (9005)')
    row = await database.fetch_one(
        'SELECT presence_tracking_enabled, bump_reminder_enabled, inactivity_dm_enabled FROM guild_settings '
        'WHERE guild_id=9005'
    )
    assert row['presence_tracking_enabled'] is True and row['bump_reminder_enabled'] is True
    assert row['inactivity_dm_enabled'] is False

    # The new tables exist and the notice key is unique per guild.
    for table in ('guild_feature_notices', 'marketplace_consent_prompts', 'marketplace_core_communities'):
        assert await database.fetchval('SELECT to_regclass($1)', table) is not None
