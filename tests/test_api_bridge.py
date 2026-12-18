"""Permission snapshot refresh when the bot is assigned or loses a role."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import nextcord
from nextcord.ext import commands

import src.cogs.admin.api_bridge as bridge_module
from src.cogs.admin.api_bridge import ApiBridge
from src.utils.safety import DatabaseQueryError, DatabaseUnavailableError


async def test_bot_role_assignment_marks_guild_and_refreshes_on_next_tick(monkeypatch, mock_db):
    guild = MagicMock(spec=nextcord.Guild, id=77)
    bot = MagicMock(spec=commands.Bot, user=SimpleNamespace(id=1), guilds=[guild], latency=0.01, outbound=None)
    bridge = ApiBridge(bot)
    bridge._ticks = 1  # Not a periodic full refresh.
    monkeypatch.setattr(bridge_module, 'db', mock_db)
    monkeypatch.setattr(bridge_module.runtime_state, 'db_available', True)
    monkeypatch.setattr(bridge_module, 'guild_snapshot', lambda g: (g.id,))
    before = MagicMock(spec=nextcord.Member, roles=[])
    await bridge.on_member_update(before, MagicMock(spec=nextcord.Member, id=2, guild=guild, roles=[9]))
    assert not bridge._dirty
    await bridge.on_member_update(before, MagicMock(spec=nextcord.Member, id=1, guild=guild, roles=[9]))
    assert bridge._dirty == {77}
    await bridge.publish()
    assert mock_db.execute.call_args.args == (bridge_module._SNAPSHOT_SQL, 77)
    assert not bridge._dirty


async def test_snapshot_query_error_keeps_later_guilds_fresh(monkeypatch, mock_db):
    guilds = [MagicMock(spec=nextcord.Guild, id=i) for i in range(76, 79)]
    bot = MagicMock(spec=commands.Bot, guilds=guilds, latency=0.01, outbound=None)
    bridge = ApiBridge(bot)
    monkeypatch.setattr(bridge_module, 'db', mock_db)
    monkeypatch.setattr(bridge_module.runtime_state, 'db_available', True)
    monkeypatch.setattr(bridge_module, 'guild_snapshot', lambda g: (g.id,))

    def write(sql, *args):
        if sql == bridge_module._SNAPSHOT_SQL and args == (77,):
            raise DatabaseQueryError('one guild cannot be upserted')

    mock_db.execute = AsyncMock(side_effect=write)
    await bridge.publish()
    await bridge.publish()
    assert bridge._dirty == {77}
    assert [
        args.args[1] for args in mock_db.execute.await_args_list if args.args[0] == bridge_module._SNAPSHOT_SQL
    ] == [76, 77, 78, 77]


async def test_failed_snapshot_retains_dirty_guild_for_retry(monkeypatch, mock_db):
    guild = MagicMock(spec=nextcord.Guild, id=77)
    bot = MagicMock(spec=commands.Bot, guilds=[guild], latency=0.01, outbound=None)
    bridge = ApiBridge(bot)
    bridge._ticks = 1
    bridge._mark(guild)
    monkeypatch.setattr(bridge_module, 'db', mock_db)
    monkeypatch.setattr(bridge_module.runtime_state, 'db_available', True)
    monkeypatch.setattr(bridge_module, 'guild_snapshot', lambda g: (g.id,))
    mock_db.execute = AsyncMock(side_effect=[None, DatabaseUnavailableError(), None, None])
    await bridge.publish()
    assert bridge._dirty == {77}
    await bridge.publish()
    assert mock_db.execute.call_args.args == (bridge_module._SNAPSHOT_SQL, 77)
    assert not bridge._dirty
