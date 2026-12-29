"""DM campaign dashboard boundary: ASGI, real auth gates, mocked Discord and persistence."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.api import auth
from src.api.app import create_app
from src.api.discord_client import ADMINISTRATOR, MANAGE_GUILD, DiscordUser, Identity, UserGuild
from src.api.routes import dm_announcements as routes
from src.api.routes.moderation import AUDIT_ACTIONS, _audit_entry
from src.cogs.admin import maintenance
from src.services import privacy_service
from src.services.dm_announcements import serialize_campaign

BASE = '/v1/guilds/42/dm-announcements'
JOBS = BASE + '/campaigns'
ME = '/v1/me/dm-preferences'
BODY = {'audience': 'role', 'role_id': '51', 'title': 'News', 'body': 'Private text', 'post_channel_id': '52'}


def identity(bits):
    return Identity(DiscordUser(123, 'owner', None, None), {42: UserGuild(42, 'guild', None, False, bits)})


@pytest.fixture
async def api(monkeypatch):
    identify = AsyncMock(return_value=identity(ADMINISTRATOR))
    monkeypatch.setattr(auth.discord_client, 'identify', identify)
    monkeypatch.setattr(auth.discord_client, 'cached_identity', lambda _: None)
    monkeypatch.setattr(auth, 'settings', auth.settings.__class__(service_token='right'))
    monkeypatch.setattr(auth, 'preauth_limiter', auth.RateLimiter(1000))
    monkeypatch.setattr(auth, 'client_limiter', auth.RateLimiter(1000))
    snapshot = {'roles': '[{"id":"51"}]', 'channels': [{'id': '52', 'type': 'text'}, {'id': '53', 'type': 'voice'}]}
    presence = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(auth, 'bot_in_guild', presence)
    conn = AsyncMock()
    conn.fetchrow.return_value = {'disabled': []}
    commits = []

    @asynccontextmanager
    async def transaction():
        try:
            yield conn
        except Exception:
            commits.append(False)
            raise
        else:
            commits.append(True)

    monkeypatch.setattr(routes, 'db', SimpleNamespace(transaction=transaction))
    dm = SimpleNamespace(
        CampaignError=routes.dm.CampaignError, serialize_campaign=Mock(side_effect=lambda r: {'id': r['id']})
    )
    for name in (
        'create_campaign',
        'confirm_campaign',
        'pause_campaign',
        'resume_campaign',
        'cancel_campaign',
        'get_campaign',
        'list_campaigns',
        'summary',
        'member_preferences',
        'set_stopped',
    ):
        setattr(dm, name, AsyncMock(return_value={'id': 7, 'claimed_at': 'private'}))
    monkeypatch.setattr(routes, 'dm', dm)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()),
        base_url='http://test',
        headers={'Authorization': 'Bearer token'},
    ) as client:
        yield SimpleNamespace(c=client, dm=dm, conn=conn, identify=identify, presence=presence, commits=commits)


async def test_manager_reads_scoped_paginated_and_no_write(api):
    api.identify.return_value = identity(MANAGE_GUILD)
    summary = {
        'stopped': 12,
        'former': 1,
        'member_count': None,
        'hold': None,
        'next_allowed_at': None,
        'next_former_allowed_at': None,
        'limits': {'per_minute': 3, 'per_day': 100},
    }
    api.dm.summary.return_value = summary
    assert (await api.c.get(BASE + '/summary')).json() == summary
    api.dm.summary.assert_awaited_once_with(42)
    api.dm.list_campaigns.return_value = [{'id': 8, 'claimed_at': 'private'}, {'id': 7}]
    page = (await api.c.get(JOBS + '?limit=1')).json()
    assert page['items'] == [{'id': 8}]
    api.dm.list_campaigns.assert_awaited_once_with(42, before_id=None, limit=2)
    api.dm.list_campaigns.return_value = []
    assert (await api.c.get(JOBS, params={'cursor': page['next_cursor']})).json()['next_cursor'] is None
    api.dm.list_campaigns.assert_awaited_with(42, before_id=8, limit=26)
    assert (await api.c.get(JOBS + '?cursor=bad')).status_code == 422
    api.dm.serialize_campaign.side_effect = serialize_campaign
    api.dm.get_campaign.return_value = dict(
        id=7,
        status='paused',
        source='dashboard',
        created_by=123,
        audience='members',
        role_id=None,
        inactive_days=None,
        title='News',
        body='Text',
        link_url=None,
        post_channel_id=None,
        posted_at=None,
        matched=50,
        reachable=50,
        sent=20,
        failed=0,
        unreachable=0,
        skipped=0,
        stops=3,
        error='many_stops',
        created_at=datetime.now(UTC),
        expires_at=None,
        started_at=None,
        completed_at=None,
        claimed_at='private',
    )
    item = (await api.c.get(JOBS + '/7')).json()
    assert item['stops'] == 3 and item['error'] == 'many_stops'
    assert item['requested_by'] == '123' and 'claimed_at' not in item
    api.dm.get_campaign.assert_awaited_once_with(42, 7)
    api.dm.get_campaign.return_value = None
    assert (await api.c.get(JOBS + '/8')).status_code == 404
    assert (await api.c.get(JOBS.replace('/42/', '/43/'))).status_code == 403
    for path in ('', '/7/pause', '/7/resume', '/7/confirm', '/7/cancel'):
        assert (await api.c.post(JOBS + path, json=BODY if not path else {'reachable': 2})).status_code == 403
    assert not api.commits
    api.identify.return_value = identity(0)
    assert (await api.c.get(JOBS)).status_code == 403


async def test_request_is_fresh_scoped_and_audited(api):
    r = await api.c.post(JOBS, json=BODY)
    assert r.status_code == 202 and r.json() == {'id': 7}
    api.identify.assert_awaited_once_with('token', fresh=True)
    api.dm.create_campaign.assert_awaited_once_with(
        api.conn,
        guild_id=42,
        actor_id=123,
        source='dashboard',
        audience='role',
        title='News',
        body='Private text',
        role_id=51,
        inactive_days=None,
        link_url=None,
        post_channel_id=52,
    )
    audit, notify = api.conn.execute.await_args_list[-2:]
    assert audit.args[1:3] == ('123', 'dashboard_dm_campaign_create') and audit.args[4] == '42'
    assert json.loads(audit.args[3]) == {'source': 'dashboard', 'campaign_id': 7}
    assert audit.args[2] in AUDIT_ACTIONS
    entry = _audit_entry(dict(id=1, user_id='123', action=audit.args[2], details=audit.args[3], created_at=None))
    assert entry['summary'] == 'campaign #7'
    assert notify.args == ("SELECT pg_notify('veka_cache', $1)", 'dm_campaign:7')
    assert api.commits == [True]


async def test_failed_campaign_audit_rolls_back_before_notification(api):
    async def execute(sql, *_args):
        if 'INSERT INTO audit_logs' in sql:
            raise RuntimeError('audit unavailable')

    api.conn.execute.side_effect = execute
    with pytest.raises(RuntimeError, match='audit unavailable'):
        await api.c.post(JOBS, json=BODY)
    assert api.commits == [False]
    assert not any('pg_notify' in call.args[0] for call in api.conn.execute.await_args_list)


async def test_validation_precedes_dispatch(api):
    for change in (
        {'role_id': 51},
        {'role_id': '123'},
        {'post_channel_id': '53'},
        {'post_channel_id': '99'},
        {'inactive_days': True},
        {'title': 'x' * 201},
        {'body': 'x' * 2001},
        {'scheduled_at': None},
        {'user_id': 9},
    ):
        assert (await api.c.post(JOBS, json=BODY | change)).status_code == 422
    for count in (False, '1', 0, -1, 2**31):
        assert (await api.c.post(JOBS + '/7/confirm', json={'reachable': count})).status_code == 422
    assert not api.commits


@pytest.mark.parametrize('action', ['confirm', 'pause', 'resume', 'cancel'])
async def test_actions_and_disabled_module(api, action):
    path = JOBS + '/7/' + action
    payload = {'reachable': 2} if action == 'confirm' else None
    method = getattr(api.dm, action + '_campaign')
    assert (await api.c.post(path, json=payload)).json() == {'id': 7}
    args = (123, 2) if payload else ()
    method.assert_awaited_once_with(api.conn, 42, 7, *args)
    api.identify.assert_awaited_once_with('token', fresh=True)
    assert api.conn.execute.await_args_list[-1].args[1] == 'dm_campaign:7'
    api.conn.fetchrow.return_value = {'disabled': ['dm_announcements']}
    r = await api.c.post(path, json=payload)
    if action in ('pause', 'cancel'):
        assert r.status_code == 200
    else:
        assert r.status_code == 409 and r.json()['error']['code'] == 'module_disabled'
        assert method.await_count == 1
    assert (await api.c.post(JOBS, json=BODY)).status_code == 409
    api.dm.create_campaign.assert_not_awaited()


@pytest.mark.parametrize(
    ('code', 'status'),
    [('not_found', 404), ('not_requester', 403), ('invalid_campaign', 422), ('count_changed', 409), ('expired', 409)],
)
async def test_refusal_rolls_back_without_notify(api, code, status):
    api.dm.confirm_campaign.side_effect = api.dm.CampaignError(code, 'refused', {'reachable': 5})
    r = await api.c.post(JOBS + '/7/confirm', json={'reachable': 2})
    assert r.status_code == status
    assert r.json()['error'] == {'code': code, 'message': 'refused', 'details': {'reachable': 5}}
    assert api.commits == [False]
    assert not any(
        'pg_notify' in call.args[0] or 'audit_logs' in call.args[0] for call in api.conn.execute.await_args_list
    )


async def test_preferences_owner_only_even_after_leaving(api):
    api.identify.return_value = Identity(DiscordUser(123, 'owner', None, None), {})
    api.conn.fetchval.return_value = True
    api.dm.member_preferences.return_value = {
        'stopped_everywhere': True,
        'items': [
            dict(
                guild_id=42,
                guild_name=None,
                left_at=None,
                user_id=123,
                stopped=False,
                include_after_leaving=True,
                changed_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ],
    }
    response = await api.c.get(ME)
    assert response.headers['cache-control'] == 'private, no-store'
    assert response.json()['stopped_everywhere'] is True
    item = response.json()['items'][0]
    assert item['guild_id'] == '42' and item['guild_name'] is None and 'user_id' not in item
    assert item['stopped'] is False and item['changed_at'].startswith('2026-01-01')
    api.dm.member_preferences.assert_awaited_once_with(123)
    for gid, stopped in ((42, True), (0, True), (0, False)):
        r = await api.c.put(f'{ME}/{gid}', json={'stopped': stopped}, headers={'X-Acting-User': '456'})
        assert r.status_code == 204 and not r.content
        api.dm.set_stopped.assert_awaited_with(api.conn, 123, gid, stopped)
        assert api.conn.execute.await_args_list[-1].args[1] == 'privacy:123'
    assert api.commits == [True, True, True]
    assert api.conn.fetchval.await_count == 1 and api.conn.fetchval.await_args.args[1:] == (42, 123)
    for method, path in [('GET', ME), ('PUT', ME + '/0'), ('PUT', ME + '/42')]:
        r = await api.c.request(
            method, path, json={'stopped': True}, headers={'X-Service-Token': 'right', 'X-Acting-User': '123'}
        )
        assert r.status_code == 403
    api.presence.assert_not_awaited()
    assert api.dm.set_stopped.await_count == 3


async def test_preferences_strict_and_no_arbitrary_guild_lookup(api):
    for payload in ({'stopped': 'false'}, {'stopped': 0}, {'stopped': True, 'user_id': '456'}, {}):
        assert (await api.c.put(ME + '/42', json=payload)).status_code == 422
    for gid in (-1, 2**63):
        assert (await api.c.put(f'{ME}/{gid}', json={'stopped': True})).status_code == 422
    api.conn.fetchval.return_value = False
    assert (await api.c.put(ME + '/43', json={'stopped': True})).status_code == 404
    api.dm.set_stopped.assert_not_awaited()
    assert (await api.c.put(ME + '/42', json={'stopped': False})).status_code == 204
    api.dm.set_stopped.assert_awaited_once_with(api.conn, 123, 42, False)


async def test_dm_export_is_member_scoped():
    database = AsyncMock()
    database.fetch.return_value = [('{"id":7}',)]
    exported = await privacy_service.export_member_data(123, database=database)
    queries = dict(privacy_service._EXPORT_QUERIES)
    for table in ('dm_campaigns', 'dm_preferences', 'dm_departures', 'dm_campaign_recipients', 'dm_dispatch_log'):
        assert exported[table] == [{'id': 7}]
        key = 'created_by' if table == 'dm_campaigns' else 'user_id'
        assert f'FROM {table} t WHERE t.{key} = $1::text::bigint' in queries[table]
        database.fetch.assert_any_await(queries[table], '123')


def test_dm_retention_and_departure_scope():
    rules = {name: (sql, days) for name, sql, days in maintenance.RETENTION_RULES}
    for name, period in [('dm_campaign_recipients', 30), ('dm_campaigns', 400)]:
        sql, days = rules[name]
        assert days == period and 'completed_at <' in sql
        assert "status IN ('completed', 'cancelled', 'failed')" in sql
    assert 'r.campaign_id = c.id' in rules['dm_campaign_recipients'][0]
    assert rules['dm_dispatch_log'][1] == 2 and 'attempted_at <' in rules['dm_dispatch_log'][0]
    sql, days = rules['dm_departures']
    assert days == 90 and 'dm_departures WHERE left_at <' in sql
    assert 'dm_preferences' not in rules  # stops are never aged out
    assert [s for s in maintenance.GUILD_PURGE_STATEMENTS if 'dm_preferences' in s] == [
        'DELETE FROM dm_preferences WHERE guild_id = $1 AND stopped_at IS NULL'
    ]
    for name in ('dm_campaigns', 'dm_dispatch_log'):
        assert f'DELETE FROM {name} WHERE guild_id = $1' in maintenance.GUILD_PURGE_STATEMENTS
    assert not any('dm_dispatch_state' in sql for sql in maintenance.GUILD_PURGE_STATEMENTS)
