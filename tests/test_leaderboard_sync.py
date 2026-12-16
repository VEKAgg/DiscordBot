from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

from src.cogs.rpg import leaderboard_sync as sync
from src.services.marketplace_core import CoreError


async def test_publish_clears_empty_or_disabled_boards_and_skips_unknown(monkeypatch):
    bot = MagicMock(guilds=[SimpleNamespace(id=i, unavailable=i == 5) for i in range(2, 6)])
    cog = sync.LeaderboardSync(bot)
    entries = [{'provider_user_id': '123', 'value': 60}]
    read = AsyncMock(return_value={('voice', 'week'): entries})
    replace = AsyncMock()
    monkeypatch.setattr(sync, 'read_boards', read)
    monkeypatch.setattr(cog.client, 'replace_leaderboard', replace)
    monkeypatch.setattr(sync.guild_modules_service, 'enabled', AsyncMock(side_effect=[True, False, None]))

    await cog._publish_boards()

    assert [args.args[0] for args in read.await_args_list] == [None, 2]
    assert replace.await_count == 27
    assert call(None, 'voice', 'week', entries) in replace.await_args_list
    assert call(2, 'xp', 'month', []) in replace.await_args_list
    assert all(args.args[-1] == [] for args in replace.await_args_list if args.args[0] == 3)
    assert {args.args[0] for args in replace.await_args_list} == {None, 2, 3}


async def test_publish_honours_retry_after_and_recovers(monkeypatch):
    cog = sync.LeaderboardSync(MagicMock())
    now = 100.0
    push = AsyncMock(side_effect=[CoreError(429, 'rate_limited', 180), None])
    monkeypatch.setattr(sync.runtime_state, 'db_available', True)
    monkeypatch.setattr(sync, 'monotonic', lambda: now)
    monkeypatch.setattr(cog, '_publish_boards', push)

    await cog.publish()
    assert cog._next_at == 280
    assert cog._backoff == 120
    now = 279
    await cog.publish()
    assert push.await_count == 1
    now = 280
    await cog.publish()
    assert push.await_count == 2
    assert cog._next_at == now + sync.SYNC_INTERVAL
    assert cog._backoff == 60
