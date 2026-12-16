"""Periodically publish Discord activity snapshots to VEKA core."""

import logging
from datetime import UTC, datetime
from time import monotonic

from nextcord.ext import commands, tasks

from src.config.config import VEKA_CORE_INSTALLATION_ID, VEKA_CORE_SERVICE_KEY, VEKA_CORE_URL
from src.core.runtime_state import runtime_state
from src.services.guild_modules_service import guild_modules_service
from src.services.leaderboard_sync import METRICS, PERIODS, read_boards
from src.services.marketplace_core import CoreClient, CoreError
from src.utils.safety import safe_background_task

logger = logging.getLogger('VEKA.leaderboard_sync')
SYNC_INTERVAL = 15 * 60
MAX_BACKOFF = 60 * 60


class LeaderboardSync(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.client = CoreClient(VEKA_CORE_URL, VEKA_CORE_SERVICE_KEY, VEKA_CORE_INSTALLATION_ID)
        self._next_at = 0.0
        self._backoff = 60

    async def cog_ready(self) -> None:
        if self.client.configured and not self.publish.is_running():
            self.publish.start()

    def cog_unload(self) -> None:
        self.publish.cancel()

    @tasks.loop(minutes=1)
    @safe_background_task(name='leaderboard_sync')
    async def publish(self) -> None:
        if not runtime_state.db_available or monotonic() < self._next_at:
            return
        try:
            await self._publish_boards()
        except CoreError as exc:
            delay = max(exc.retry_after, self._backoff)
            self._next_at = monotonic() + delay
            self._backoff = min(self._backoff * 2, MAX_BACKOFF)
            logger.warning('Leaderboard sync paused after core HTTP %d; retry in %ds', exc.status, delay)
        else:
            self._next_at = monotonic() + SYNC_INTERVAL
            self._backoff = 60

    @publish.after_loop
    async def close_client(self) -> None:
        await self.client.close()

    async def _publish_boards(self) -> None:
        today = datetime.now(UTC).date()
        for guild_id in [None, *(guild.id for guild in self.bot.guilds if not guild.unavailable)]:
            enabled = True if guild_id is None else await guild_modules_service.enabled(guild_id, 'leaderboards')
            if enabled is None:  # Do not publish or replace existing boards on ambiguous state.
                continue
            boards = await read_boards(guild_id, today) if enabled else {}
            for metric in METRICS:
                for period in PERIODS:
                    await self.client.replace_leaderboard(guild_id, metric, period, boards.get((metric, period), []))


def setup(bot: commands.Bot) -> None:
    bot.add_cog(LeaderboardSync(bot))
