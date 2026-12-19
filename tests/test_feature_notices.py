from typing import Any, cast

"""Feature notices: destination order, once-only sends and the "Turn off" button."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

import src.services.feature_notices as feature_notices


def _resource(name, *, ok=True):
    return SimpleNamespace(name=name, ok=ok)


def _guild(owner=SimpleNamespace(id=1)):
    return SimpleNamespace(
        id=7,
        name='Guild',
        me=object(),
        owner=owner,
        public_updates_channel=_resource('community_updates'),
        system_channel=_resource('system_channel'),
    )


def _patch_destinations(monkeypatch, resolved):
    async def resolve(_guild, key):
        return resolved.get(key)

    monkeypatch.setattr(feature_notices.guild_settings_service, 'resolve_channel', resolve)
    monkeypatch.setattr(feature_notices, '_can_post', lambda channel, _guild: bool(getattr(channel, 'ok', False)))


async def _destinations(monkeypatch, resolved):
    _patch_destinations(monkeypatch, resolved)
    guild = _guild()
    return [(name, target) async for name, target in feature_notices._destinations(guild)]


async def test_destination_order_prefers_admin_channels(monkeypatch):
    destinations = await _destinations(
        monkeypatch,
        {
            'staff_channel_id': _resource('staff'),
            'log_channel_id': _resource('log'),
            'alert_channel_id': _resource('alert'),
        },
    )
    assert [name for name, _ in destinations] == [
        'staff_channel_id',
        'log_channel_id',
        'alert_channel_id',
        'community_updates',
        'owner_dm',
        'system_channel',
    ]


async def test_unusable_admin_channels_are_skipped(monkeypatch):
    destinations = await _destinations(
        monkeypatch,
        {
            'staff_channel_id': _resource('staff', ok=False),
            'log_channel_id': _resource('log', ok=False),
            'alert_channel_id': _resource('alert', ok=False),
        },
    )
    assert [name for name, _ in destinations] == ['community_updates', 'owner_dm', 'system_channel']


async def test_settings_failure_falls_through_to_discord_channels(monkeypatch):
    async def resolve(_guild, _key):
        raise RuntimeError('settings unavailable')

    monkeypatch.setattr(feature_notices.guild_settings_service, 'resolve_channel', resolve)
    monkeypatch.setattr(feature_notices, '_can_post', lambda channel, _guild: bool(getattr(channel, 'ok', False)))
    names = [name async for name, _ in feature_notices._destinations(_guild())]
    assert names == ['community_updates', 'owner_dm', 'system_channel']


def _outcome(ok=True):
    return SimpleNamespace(ok=ok)


async def test_notify_once_sends_once_and_records_the_destination(monkeypatch, mock_db):
    monkeypatch.setattr(feature_notices, 'db', mock_db)
    monkeypatch.setattr(feature_notices, 'already_sent', AsyncMock(side_effect=[False, True]))
    target = _resource('staff')

    async def destinations(_guild):
        yield 'staff_channel_id', target

    monkeypatch.setattr(feature_notices, '_destinations', destinations)
    send = AsyncMock(return_value=_outcome())
    monkeypatch.setattr(feature_notices.outbound, 'send', send)

    embed = MagicMock()
    assert await feature_notices.notify_once(_guild(), 'defaults_v1', embed) is True
    assert await feature_notices.notify_once(_guild(), 'defaults_v1', embed) is False
    send.assert_awaited_once()
    sql, guild_id, notice, destination = mock_db.execute.call_args.args
    assert 'INSERT INTO guild_feature_notices' in sql
    assert (guild_id, notice, destination) == (7, 'defaults_v1', 'staff_channel_id')


async def test_notify_once_dms_the_owner_only_as_a_fallback(monkeypatch, mock_db):
    monkeypatch.setattr(feature_notices, 'db', mock_db)
    monkeypatch.setattr(feature_notices, 'already_sent', AsyncMock(return_value=False))
    owner = SimpleNamespace(id=1)

    async def destinations(_guild):
        yield 'owner_dm', owner

    monkeypatch.setattr(feature_notices, '_destinations', destinations)
    send, dm = AsyncMock(), AsyncMock(return_value=_outcome())
    monkeypatch.setattr(feature_notices.outbound, 'send', send)
    monkeypatch.setattr(feature_notices.outbound, 'dm', dm)

    assert await feature_notices.notify_once(_guild(), 'defaults_v1', MagicMock())
    dm.assert_awaited_once()
    send.assert_not_awaited()
    assert mock_db.execute.call_args.args[3] == 'owner_dm'


async def test_notify_once_does_not_record_when_nothing_was_sent(monkeypatch, mock_db):
    monkeypatch.setattr(feature_notices, 'db', mock_db)
    monkeypatch.setattr(feature_notices, 'already_sent', AsyncMock(return_value=False))
    monkeypatch.setattr(feature_notices, '_destinations', lambda _guild: _empty_destinations())
    assert await feature_notices.notify_once(_guild(), 'defaults_v1', MagicMock()) is False
    mock_db.execute.assert_not_awaited()


async def _empty_destinations():
    return
    yield  # pragma: no cover - an async generator with no items


def _guild_for_button(*, manage_guild, member_found=True, owner_id=1):
    member = SimpleNamespace(id=5, guild_permissions=SimpleNamespace(manage_guild=manage_guild))
    guild = SimpleNamespace(
        id=7,
        name='Guild',
        owner=SimpleNamespace(id=owner_id),
        get_member=MagicMock(return_value=member if member_found else None),
    )
    interaction = SimpleNamespace(
        data={'custom_id': 'veka:off:activity:7'},
        user=SimpleNamespace(id=5),
        client=SimpleNamespace(get_guild=MagicMock(return_value=guild)),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    return interaction, member


async def test_foreign_custom_id_is_not_ours():
    interaction, _member = _guild_for_button(manage_guild=True)
    interaction.data = {'custom_id': 'mpc-own:yes:1'}
    assert await feature_notices.handle_off_button(interaction) is False
    interaction.response.send_message.assert_not_awaited()


async def test_button_refuses_members_without_manage_server(monkeypatch):
    interaction, _member = _guild_for_button(manage_guild=False)
    monkeypatch.setattr(feature_notices, 'disable_module', AsyncMock())
    assert await feature_notices.handle_off_button(interaction) is True
    message = interaction.response.send_message.call_args.args[0]
    assert 'Only members with Manage Server' in message
    cast(Any, feature_notices.disable_module).assert_not_awaited()


async def test_button_turns_a_module_off(monkeypatch):
    interaction, _member = _guild_for_button(manage_guild=True)
    disable = AsyncMock(return_value=True)
    monkeypatch.setattr(feature_notices, 'disable_module', disable)
    assert await feature_notices.handle_off_button(interaction) is True
    disable.assert_awaited_once_with(7, 'activity', 5)
    assert 'Activity is now off in Guild' in interaction.response.send_message.call_args.args[0]


async def test_button_turns_a_setting_off_with_an_audit_row(monkeypatch, mock_db):
    interaction, _member = _guild_for_button(manage_guild=True)
    interaction.data = {'custom_id': 'veka:off:presence_tracking_enabled:7'}
    monkeypatch.setattr(feature_notices, 'db', mock_db)
    monkeypatch.setattr(
        feature_notices.guild_settings_service,
        'get_settings',
        AsyncMock(return_value=SimpleNamespace(presence_tracking_enabled=True)),
    )
    update = AsyncMock()
    monkeypatch.setattr(feature_notices.guild_settings_service, 'update_settings', update)
    assert await feature_notices.handle_off_button(interaction) is True
    update.assert_awaited_once_with(7, presence_tracking_enabled=False)
    sql = mock_db.execute.call_args.args[0]
    details = json.loads(mock_db.execute.call_args.args[2])
    assert 'feature_notice_setting_off' in sql
    assert details['changes'] == {'presence_tracking_enabled': {'from': True, 'to': False}}
    assert 'Activity tracking is now off in Guild' in interaction.response.send_message.call_args.args[0]


async def test_button_refuses_a_locked_module(monkeypatch):
    interaction, _member = _guild_for_button(manage_guild=True)
    interaction.data = {'custom_id': 'veka:off:privacy:7'}
    monkeypatch.setattr(feature_notices, 'disable_module', AsyncMock())
    await feature_notices.handle_off_button(interaction)
    assert 'cannot be turned off here' in interaction.response.send_message.call_args.args[0]
    cast(Any, feature_notices.disable_module).assert_not_awaited()


def _tx(conn):
    @asynccontextmanager
    async def transaction():
        yield conn

    return transaction


async def test_disable_module_audits_and_notifies_the_cache(monkeypatch, mock_db):
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={'disabled': []})
    monkeypatch.setattr(feature_notices, 'db', mock_db)
    monkeypatch.setattr(mock_db, 'transaction', _tx(conn), raising=False)
    assert await feature_notices.disable_module(7, 'activity', 42) is True
    audit = [c.args for c in conn.execute.call_args_list if c.args[0].startswith('INSERT INTO audit_logs')]
    assert audit and audit[0][1] == '42'
    assert json.loads(audit[0][2])['changes'] == {'activity': {'from': True, 'to': False}}
    assert any(c.args == ("SELECT pg_notify('veka_cache', $1)", 'modules:7') for c in conn.execute.call_args_list)
    assert conn.execute.await_args_list[-1] == call("SELECT pg_notify('veka_cache', $1)", 'modules:7')


async def test_disable_module_reports_an_already_off_module(monkeypatch, mock_db):
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetchrow = AsyncMock(return_value={'disabled': ['activity']})
    monkeypatch.setattr(feature_notices, 'db', mock_db)
    monkeypatch.setattr(mock_db, 'transaction', _tx(conn), raising=False)
    assert await feature_notices.disable_module(7, 'activity', 42) is False
    assert not [c for c in conn.execute.call_args_list if c.args[0].startswith('INSERT INTO audit_logs')]


@pytest.mark.parametrize('module', list(feature_notices.OFF_SETTINGS))
def test_off_settings_are_writable_guild_settings(module):
    from src.services.guild_settings_service import _WRITABLE_FIELDS

    assert module in _WRITABLE_FIELDS
