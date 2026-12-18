from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from src.cogs.rpg import leaderboard_sync as sync
from src.services.marketplace_core import CoreError
from src.utils.safety import DatabaseQueryError


@pytest.fixture
def worker(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(sync, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(sync.runtime_state, 'db_available', True)
    read = AsyncMock(return_value={})
    replace = AsyncMock()
    enabled = AsyncMock(return_value=True)
    monkeypatch.setattr(sync, 'read_boards', read)
    monkeypatch.setattr(sync.CoreClient, 'replace_leaderboard', replace)
    monkeypatch.setattr(sync.guild_modules_service, 'enabled', enabled)

    def build(count=0):
        return sync.LeaderboardSync(
            MagicMock(guilds=[SimpleNamespace(id=i, unavailable=False) for i in range(1, count + 1)])
        )

    return SimpleNamespace(build=build, read=read, replace=replace, enabled=enabled, clock=clock)


async def test_publish_clears_empty_or_disabled_boards_and_skips_unknown(worker):
    cog = worker.build(4)
    cog.bot.guilds[-1].unavailable = True
    entries = [{'provider_user_id': '123', 'value': 60}]
    worker.read.return_value = {('voice', 'week'): entries}
    worker.enabled.side_effect = [True, False, None]

    await cog.publish()

    assert [args.args[0] for args in worker.read.await_args_list] == [None, 1]
    assert worker.replace.await_count == 27
    assert call(None, 'voice', 'week', entries) in worker.replace.await_args_list
    assert call(1, 'xp', 'month', []) in worker.replace.await_args_list
    assert all(args.args[-1] == [] for args in worker.replace.await_args_list if args.args[0] == 2)
    assert {args.args[0] for args in worker.replace.await_args_list} == {None, 1, 2}


@pytest.mark.parametrize(
    'failures, end, attempts, expected_puts, expected_reads',
    [(1, 420, 2, 910, 102), (100, 420, 3, 911, 103), (3, 780, 4, 912, 104)],
)
async def test_many_guilds_only_retry_rejected_board(worker, failures, end, attempts, expected_puts, expected_reads):
    cog = worker.build(100)
    bad = (10, 'messages', 'all')
    puts: Counter[tuple[int | None, str, str]] = Counter()

    def put(guild, metric, period, _entries):
        key = (guild, metric, period)
        puts[key] += 1
        if key == bad and puts[key] <= failures:
            raise CoreError(422, 'invalid')

    worker.replace.side_effect = put
    for now in range(0, end + 1, 60):
        worker.clock.now = now
        before = worker.read.await_count
        await cog.publish()
        assert worker.read.await_count - before <= sync.SCOPES_PER_TICK

    assert len(puts) == 909  # Global + all 100 guilds, nine boards apiece.
    assert puts.pop(bad) == attempts
    assert set(puts.values()) == {1}
    assert worker.replace.await_count == expected_puts
    assert worker.read.await_count == expected_reads


async def test_rate_limit_pauses_every_scope_and_resumes_with_fresh_payload(worker):
    cog = worker.build(2)
    stale = [{'provider_user_id': '123', 'value': 30}]
    pending = ('xp', 'all')
    worker.read.return_value = {pending: stale}
    worker.replace.side_effect = [None, None, CoreError(429, 'rate_limited', 180)]

    await cog.publish()
    assert worker.replace.await_count == 3
    worker.clock.now = 179
    await cog.publish()
    assert worker.replace.await_count == 3
    assert worker.read.await_count == 1

    worker.clock.now = 180
    worker.read.return_value = {}  # Simulates deletion while waiting; do not replay old entries.
    worker.replace.side_effect = None
    await cog.publish()
    attempted = [args.args[:3] for args in worker.replace.await_args_list]
    assert attempted[3][0] == 1  # Older pending scopes proceed first.
    assert attempted.count((None, 'xp', 'week')) == 1
    assert attempted.count((None, 'xp', 'month')) == 1
    assert attempted.count((None, *pending)) == 2
    assert call(None, *pending, []) in worker.replace.await_args_list
    assert worker.replace.await_count == 28

    worker.clock.now = sync.SYNC_INTERVAL
    worker.replace.reset_mock()
    await cog.publish()
    assert worker.replace.await_args_list == [call(None, 'xp', 'week', []), call(None, 'xp', 'month', [])]


async def test_transport_outage_backs_off_without_repeated_probes(worker):
    cog = worker.build(3)
    worker.replace.side_effect = CoreError(503, 'core_unavailable')
    for now in (0, 59, 60, 179, 180, 419):
        worker.clock.now = now
        await cog.publish()
    assert [args.args[0] for args in worker.replace.await_args_list] == [None, 1, 2]
    assert worker.read.await_count == 3


async def test_module_change_during_retry_replaces_previously_successful_boards(worker):
    cog = worker.build(1)
    entries = [{'provider_user_id': '124', 'value': 30}]
    worker.read.return_value = {key: entries for key in sync.BOARD_KEYS}
    worker.replace.side_effect = [None] * 10 + [CoreError(429, 'rate_limited')]
    await cog.publish()
    assert call(1, 'xp', 'week', entries) in worker.replace.await_args_list

    worker.replace.reset_mock(side_effect=True)
    worker.enabled.return_value = None
    worker.clock.now = 60
    await cog.publish()
    worker.replace.assert_not_awaited()

    worker.enabled.return_value = False
    worker.clock.now = 120
    await cog.publish()
    assert worker.replace.await_args_list == [call(1, *key, []) for key in sync.BOARD_KEYS]
    assert worker.read.await_count == 2  # Neither ambiguous nor disabled policy reads the aggregate.


async def test_query_failure_does_not_starve_other_scopes(worker):
    cog = worker.build(2)
    worker.read.side_effect = [{}, DatabaseQueryError('bad aggregate'), {}, {}]
    await cog.publish()
    assert {args.args[0] for args in worker.replace.await_args_list} == {None, 2}
    worker.replace.reset_mock()
    worker.clock.now = 60
    await cog.publish()
    assert worker.replace.await_args_list == [call(1, *key, []) for key in sync.BOARD_KEYS]


async def test_time_budget_and_restart_reread_policy_and_progress(worker):
    cog = worker.build(2)

    def slow_put(*_args):
        worker.clock.now += 20

    worker.replace.side_effect = slow_put
    await cog.publish()
    assert worker.replace.await_count == 3  # Third request passes the soft deadline; no fourth starts.
    assert worker.read.await_count == 1

    # Restart makes fresh idempotent replacements; it doesn't retain the old schedule or policy.
    fresh_cog = worker.build(1)
    worker.replace.reset_mock(side_effect=True)
    worker.enabled.return_value = False
    await fresh_cog.publish()
    assert {args.args[0] for args in worker.replace.await_args_list} == {None, 1}
    assert worker.replace.await_count == 18
    assert worker.read.await_count == 2
