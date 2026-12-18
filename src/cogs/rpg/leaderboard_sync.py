"""Periodically publish Discord activity snapshots to VEKA core."""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic

from nextcord.ext import commands, tasks

from src.config.config import VEKA_CORE_INSTALLATION_ID, VEKA_CORE_SERVICE_KEY, VEKA_CORE_URL
from src.core.runtime_state import runtime_state
from src.services.guild_modules_service import guild_modules_service
from src.services.leaderboard_sync import METRICS, PERIODS, read_boards
from src.services.marketplace_core import CoreClient, CoreError
from src.utils.safety import DatabaseUnavailableError, safe_background_task

logger = logging.getLogger('VEKA.leaderboard_sync')
SYNC_INTERVAL = 15 * 60
MIN_BACKOFF = 60
MAX_BACKOFF = 60 * 60
SCOPES_PER_TICK = 20
TICK_BUDGET = 45  # Soft wall-clock budget; an in-flight I/O is allowed to finish.
BOARD_KEYS = tuple((metric, period) for metric in METRICS for period in PERIODS)


@dataclass
class ScopeSchedule:
    due: dict[tuple[str, str], float] = field(default_factory=lambda: dict.fromkeys(BOARD_KEYS, 0.0))
    backoff: dict[tuple[str, str], int] = field(default_factory=dict)
    enabled: bool | None = None
    check_at: float = 0.0

    @property
    def next_at(self) -> float:
        return max(self.check_at, min(self.due.values()))


class LeaderboardSync(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.client = CoreClient(VEKA_CORE_URL, VEKA_CORE_SERVICE_KEY, VEKA_CORE_INSTALLATION_ID)
        self._scopes: dict[int | None, ScopeSchedule] = {}
        self._core_retry_at = 0.0
        self._core_backoff = MIN_BACKOFF

    async def cog_ready(self) -> None:
        if self.client.configured and not self.publish.is_running():
            self.publish.start()

    def cog_unload(self) -> None:
        self.publish.cancel()

    @tasks.loop(minutes=1)
    @safe_background_task(name='leaderboard_sync')
    async def publish(self) -> None:
        now = monotonic()
        if not runtime_state.db_available or now < self._core_retry_at:
            return

        current = [None, *(guild.id for guild in self.bot.guilds if not guild.unavailable)]
        self._scopes = {
            guild_id: self._scopes.get(guild_id) or ScopeSchedule(due=dict.fromkeys(BOARD_KEYS, now))
            for guild_id in current
        }
        # Oldest due first, so newly due scopes cannot cut the line.
        due = sorted(self._scopes, key=lambda guild_id: self._scopes[guild_id].next_at)
        deadline = now + TICK_BUDGET
        for guild_id in due[:SCOPES_PER_TICK]:
            scope = self._scopes[guild_id]
            if scope.next_at > now or monotonic() >= deadline or not runtime_state.db_available:
                break
            try:
                await self._publish_scope(guild_id, scope, deadline)
            except DatabaseUnavailableError as exc:
                scope.check_at = monotonic() + MIN_BACKOFF
                logger.warning('Leaderboard aggregate unavailable for %s: %s', guild_id, type(exc).__name__)
            if monotonic() < self._core_retry_at:
                break

    @publish.after_loop
    async def close_client(self) -> None:
        await self.client.close()

    async def _publish_scope(self, guild_id: int | None, scope: ScopeSchedule, deadline: float) -> None:
        enabled = True if guild_id is None else await guild_modules_service.enabled(guild_id, 'leaderboards')
        if not runtime_state.db_available or enabled is None:
            # Unknown policy isn't an instruction to clear. Recheck it next tick.
            scope.check_at = monotonic() + MIN_BACKOFF
            return
        if enabled != scope.enabled:
            # Even successful boards must be replaced when the module switches between publish and clear.
            scope.enabled = enabled
            scope.due = dict.fromkeys(BOARD_KEYS, 0.0)
            scope.backoff.clear()
        now = monotonic()
        if now >= deadline:
            return
        due = [key for key in sorted(scope.due, key=scope.due.__getitem__) if scope.due[key] <= now]
        # Read once per attempted scope, but never retain payloads across ticks (activity and privacy can change).
        boards = await read_boards(guild_id, datetime.now(UTC).date()) if enabled else {}
        for metric, period in due:
            if monotonic() >= deadline or not runtime_state.db_available:
                break
            key = (metric, period)
            try:
                await self.client.replace_leaderboard(guild_id, metric, period, boards.get(key, []))
            except CoreError as exc:
                delay = scope.backoff.get(key, MIN_BACKOFF)
                scope.due[key] = monotonic() + delay
                scope.backoff[key] = min(delay * 2, MAX_BACKOFF)
                if self._pause_core(exc):
                    # Give older pending scopes a turn when core recovers; this board remains due for retry.
                    scope.check_at = self._core_retry_at
                    scope.due[key] = max(scope.due[key], self._core_retry_at)
                    break
                logger.warning(
                    'Leaderboard board %s/%s/%s rejected (HTTP %d); retry in %ds', guild_id, *key, exc.status, delay
                )
            else:
                scope.due[key] = monotonic() + SYNC_INTERVAL
                scope.backoff.pop(key, None)
                self._core_backoff = MIN_BACKOFF

    def _pause_core(self, exc: CoreError) -> bool:
        # Authentication, throttling and availability failures may affect every scope. In particular,
        # do not continue probing other boards after a 429 (even with no Retry-After header).
        if exc.status not in (401, 403, 429) and exc.status < 500 and not exc.retry_after:
            return False
        delay = max(exc.retry_after, self._core_backoff)
        self._core_retry_at = monotonic() + delay
        self._core_backoff = min(self._core_backoff * 2, MAX_BACKOFF)
        logger.warning('Leaderboard sync paused after core HTTP %d; retry in %ds', exc.status, delay)
        return True


def setup(bot: commands.Bot) -> None:
    bot.add_cog(LeaderboardSync(bot))
