import asyncio
import logging
import time
from datetime import UTC, datetime

import aiohttp
import nextcord
from dotenv import load_dotenv
from nextcord.errors import ApplicationCheckFailure
from nextcord.ext import commands

from src.config.config import BOT_PREFIX, DISCORD_TOKEN
from src.core.cache_listener import CacheHandler, cache_listener
from src.core.lifecycle import run_cog_ready_hooks
from src.core.runtime_state import runtime_state
from src.database.database import db
from src.utils.logger import get_logger, setup_logging
from src.utils.safety import (
    AppPermissionDenied,
    DatabaseQueryError,
    DatabaseUnavailableError,
    ExternalRequestError,
    PermissionDenied,
    ValidationError,
    format_context,
    safe_send,
)

logger = get_logger('VEKA.core')

EXTENSIONS = [
    'src.cogs.admin.basic',
    'src.cogs.admin.help',
    'src.cogs.admin.health',
    'src.cogs.admin.moderation',
    'src.cogs.admin.notifications',
    'src.cogs.admin.honeypot',
    'src.cogs.admin.massunban',
    'src.cogs.admin.dm_announcements',
    'src.cogs.admin.maintenance',
    'src.cogs.admin.api_bridge',
    'src.cogs.admin.setup',
    'src.cogs.admin.operator',
    'src.cogs.admin.welcome',
    'src.cogs.networking.networking',
    'src.cogs.marketplace.marketplace',
    'src.cogs.admin.notices',
    'src.cogs.resources.feeds',
    'src.cogs.mentorship',
    'src.cogs.marketplace_enhanced',
    'src.cogs.portfolio.portfolio_manager',
    # 'src.cogs.radio.radio',  # disabled until needed — spoken-word only, see AGENTS.md "Content policy"
    'src.cogs.rpg.rpg_manager',
    'src.cogs.rpg.leaderboard_sync',
    'src.cogs.stats',
    'src.cogs.privacy',
    'src.cogs.external.info',
    'src.cogs.external.export',
    'src.cogs.status',
]


def get_intents() -> nextcord.Intents:
    intents = nextcord.Intents.default()
    intents.message_content = True
    intents.members = True
    intents.guilds = True
    intents.voice_states = True
    intents.presences = True
    return intents


def build_bot() -> commands.Bot:
    # Never ping @everyone/@here or roles unless a send explicitly opts in (defence in depth, audit L-16).
    allowed_mentions = nextcord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=True)
    bot = commands.Bot(
        command_prefix=BOT_PREFIX, intents=get_intents(), help_command=None, allowed_mentions=allowed_mentions
    )
    bot.runtime_state = runtime_state  # type: ignore[attr-defined]
    bot.notifier = None  # type: ignore[attr-defined]
    from src.services.operators import operators

    operators.bind(bot)
    from src.core.module_checks import register_module_checks

    register_module_checks(bot)
    return bot


async def initialize_database() -> None:
    try:
        await db.connect()
        runtime_state.db_available = True
        logger.info('PostgreSQL database connected')
    except Exception as exc:
        runtime_state.db_available = False
        runtime_state.degraded_features.append('database')
        logger.error('Database connection failed: %s', exc, exc_info=True)
        return

    try:
        await db.run_migrations()
        logger.info('Database migrations applied')
    except Exception as exc:
        logger.error('Database migrations failed (DB remains available): %s', exc, exc_info=True)
        runtime_state.degraded_features.append('migrations')


_migration_retry = {'at': 0.0, 'delay': 15.0}  # backoff for re-running migrations after a failure


async def recover_after_db_available(bot: commands.Bot) -> None:
    """Finish startup work that a database outage blocked: pending migrations and failed cog_ready hooks.

    Called by the health check on every tick while the DB is available; both steps are no-ops once done.
    """
    if not runtime_state.db_available:
        return
    pending = 'database' in runtime_state.degraded_features or 'migrations' in runtime_state.degraded_features
    if pending and time.monotonic() >= _migration_retry['at']:
        try:
            await db.run_migrations()
        except Exception as exc:
            _migration_retry['delay'] = min(_migration_retry['delay'] * 2, 1800.0)
            _migration_retry['at'] = time.monotonic() + _migration_retry['delay']
            logger.error(
                'Deferred database migrations failed (next retry in %.0fs): %s', _migration_retry['delay'], exc
            )
        else:
            for feature in ('database', 'migrations'):
                while feature in runtime_state.degraded_features:
                    runtime_state.degraded_features.remove(feature)
            logger.info('Deferred database migrations applied')
    await run_cog_ready_hooks(bot)


def load_extensions(bot: commands.Bot, extensions: list[str]) -> None:
    for extension in extensions:
        try:
            bot.load_extension(extension)
            runtime_state.loaded_cogs.append(extension)
            logger.info(f'Loaded extension: {extension}')
        except Exception as exc:
            runtime_state.failed_cogs.append(extension)
            runtime_state.degraded_features.append(extension)
            logger.error(f'Failed to load extension {extension}: {exc}', exc_info=True)


def register_cache_handlers(bot: commands.Bot) -> None:
    """Invalidate the bot's caches when the dashboard API changes data (see src/core/cache_listener.py)."""
    from src.services.guild_modules_service import guild_modules_service
    from src.services.guild_settings_service import guild_settings_service

    async def _modules_changed(ident: str | None = None) -> None:
        if ident is not None and not ident.isdigit():
            return
        guild_id = int(ident) if ident is not None else None
        guild_modules_service.invalidate_cache(guild_id)
        cog = bot.get_cog('MassUnban')
        resume = getattr(cog, 'resume_module_jobs', None)
        if resume is not None:
            await resume(guild_id)

    cache_listener.register('modules', CacheHandler(on_notify=_modules_changed, reset=_modules_changed))

    def _cog_call(name: str, method: str, *args):
        cog = bot.get_cog(name)
        fn = getattr(cog, method, None) if cog is not None else None
        return fn(*args) if fn is not None else None

    # Reload rather than just drop: sync readers (RBAC cooldown bypass, footer) only see cached
    # settings, so an emptied entry would fall back to permission-only until something reloaded it.
    async def _settings_changed(ident: str) -> None:
        if not ident.isdigit():
            return
        guild_settings_service.invalidate_cache(int(ident))
        await guild_settings_service.get_settings(int(ident))

    async def _settings_reset() -> None:
        guild_settings_service.invalidate_cache()
        await guild_settings_service.warm_cache()

    cache_listener.register('guild_settings', CacheHandler(on_notify=_settings_changed, reset=_settings_reset))
    cache_listener.register(
        'honeypots',
        CacheHandler(
            on_notify=lambda _ident: _cog_call('Honeypot', '_invalidate_cache'),
            reset=lambda: _cog_call('Honeypot', '_invalidate_cache'),
        ),
    )
    cache_listener.register(
        'privacy',
        CacheHandler(
            on_notify=lambda ident: _cog_call('RPGManager', 'reload_opt_in', int(ident)) if ident.isdigit() else None,
            reset=lambda: _cog_call('RPGManager', 'load_opt_ins'),
        ),
    )
    cache_listener.register(
        'massunban',
        CacheHandler(
            on_notify=lambda ident: (
                _cog_call('MassUnban', 'handle_dashboard_job', int(ident)) if ident.isdigit() else None
            ),
            reset=lambda: _cog_call('MassUnban', 'process_dashboard_jobs'),
        ),
    )
    cache_listener.register(
        'dm_campaign',
        CacheHandler(
            on_notify=lambda ident: (
                _cog_call('DMAnnouncements', 'handle_campaign', int(ident)) if ident.isdigit() else None
            ),
            reset=lambda: _cog_call('DMAnnouncements', 'process_requests'),
        ),
    )


def configure_bot_events(bot: commands.Bot) -> None:
    from nextcord.ext import tasks

    from src.services.guild_settings_service import guild_settings_service
    from src.services.operators import REFRESH_INTERVAL_MINUTES, operators

    CONSECUTIVE_HEALTHY_REQUIRED = 3

    @tasks.loop(minutes=REFRESH_INTERVAL_MINUTES)
    async def operator_refresh_loop():
        await operators.refresh()

    @tasks.loop(seconds=30)
    async def db_health_check():
        was_available = runtime_state.db_available
        try:
            if db.pool is None:
                try:
                    await db.connect()
                except Exception as exc:
                    # A raw connect error (refused, bad auth, …) would otherwise escape and stop the loop.
                    raise DatabaseUnavailableError(f'connect failed: {type(exc).__name__}') from exc
            await db.ping()

            # --- Ping succeeded ---
            if not was_available:
                # Recovering from outage — require N consecutive healthy pings
                healthy_count = runtime_state.alert_state_cache.get('healthy_count', 0) + 1
                runtime_state.alert_state_cache['healthy_count'] = healthy_count

                if healthy_count >= CONSECUTIVE_HEALTHY_REQUIRED:
                    runtime_state.db_available = True
                    runtime_state.last_db_error = None
                    runtime_state.last_recovery_time = datetime.now(UTC)
                    runtime_state.alert_state_cache.pop('healthy_count', None)
                    if hasattr(bot, 'notifier'):
                        bot.notifier.clear_cooldown('db_unavailable')
                        await bot.notifier.send_alert(
                            title='Database Reconnected',
                            description='The PostgreSQL database connection has been restored.',
                            severity='INFO',
                            dedupe_key='db_reconnected',
                            cooldown_minutes=10,
                        )
                    logger.info('Database connection restored.')
                else:
                    logger.info(
                        'Database ping succeeded (%d/%d consecutive healthy checks)',
                        healthy_count,
                        CONSECUTIVE_HEALTHY_REQUIRED,
                    )
            else:
                # Already healthy — reset counter
                runtime_state.alert_state_cache.pop('healthy_count', None)

            # Retry startup work blocked by an outage (migrations, failed cog_ready hooks).
            await recover_after_db_available(bot)

        except DatabaseUnavailableError:
            # --- Ping failed ---
            runtime_state.alert_state_cache.pop('healthy_count', None)

            # Try to recover the pool immediately
            try:
                await db.reconnect()
                await db.ping()  # retry on fresh pool
                # ping() marks the runtime unavailable on failure; restore the prior healthy
                # state after a transient blip, but retain the recovery threshold for an outage.
                runtime_state.db_available = was_available
                await recover_after_db_available(bot)
                logger.info('Database recovered immediately via reconnect.')
                return  # transient blip, no alert
            except Exception:
                pass  # still down (reconnect can raise raw asyncpg/OS errors)

            if was_available:
                runtime_state.db_available = False
                if hasattr(bot, 'notifier'):
                    await bot.notifier.send_alert(
                        title='Database Unavailable',
                        description='The PostgreSQL database connection was lost. Running in degraded mode.',
                        severity='CRITICAL',
                        dedupe_key='db_unavailable',
                        cooldown_minutes=60,
                    )
                logger.error('Database connection lost. Operating in degraded mode.')

    @bot.event
    async def on_ready():
        if getattr(bot, '_veka_ready', False):
            return
        bot._veka_ready = True  # type: ignore[attr-defined]
        runtime_state.startup_time = datetime.now(UTC)  # uptime counts from ready, not import (L-01)

        from src.services.admin_notifier import AdminNotifier

        bot.notifier = AdminNotifier(bot)  # type: ignore[attr-defined]

        from src.utils.outbound import outbound

        async def _breaker_alert(title: str, description: str) -> None:
            await bot.notifier.send_alert(  # type: ignore[attr-defined]
                title=title, description=description, severity='WARN', dedupe_key=f'outbound:{title}'
            )

        outbound.bind(bot, alert=_breaker_alert)

        await initialize_database()

        # Platform operators (Developer Portal team) and the warm guild-settings cache that the
        # sync RBAC/rate-limit readers rely on. Both degrade loudly but never block startup.
        await operators.refresh()
        operator_refresh_loop.start()
        await guild_settings_service.warm_cache()

        from src.core.checks import StartupChecks

        await StartupChecks.run_all_checks()

        await bot.notifier.send_startup_summary()  # type: ignore[attr-defined]

        db_health_check.start()

        # nextcord never calls Cog.cog_load; start each cog's async setup now that the DB is up (H-01).
        await run_cog_ready_hooks(bot)

        register_cache_handlers(bot)
        cache_listener.start()

        migrations_state = 'degraded' if 'migrations' in runtime_state.degraded_features else 'ok'
        logger.info(f'{bot.user} is ready. DB available={runtime_state.db_available} migrations={migrations_state}')

        try:
            await bot.sync_all_application_commands()
        except Exception as exc:
            logger.warning(f'Application command sync failed: {exc}')

    @bot.event
    async def on_disconnect():
        logger.warning('Gateway disconnected (DB pool left open for health-check recovery)')

    def _handle_command_error_common(original_error: Exception) -> str | None:
        """Shared error classification for both prefix and slash commands. Returns user message or None."""
        if isinstance(original_error, commands.CommandNotFound):
            return 'Command not found. Use /help or !help to see available commands.'
        if isinstance(original_error, PermissionDenied | AppPermissionDenied):
            return str(original_error)
        if isinstance(original_error, commands.CheckFailure | ApplicationCheckFailure):
            return 'You do not have permission to use this command.'
        if isinstance(original_error, commands.CommandOnCooldown):
            return f'This command is on cooldown. Try again in {original_error.retry_after:.1f}s.'
        if isinstance(original_error, DatabaseQueryError):
            return None  # a bug, not an outage: fall through to the generic internal-error reply
        if isinstance(original_error, DatabaseUnavailableError):
            return (
                'This feature is temporarily unavailable due to database connectivity issues. Please try again later.'
            )
        if isinstance(
            original_error,
            commands.BadArgument | commands.MissingRequiredArgument | commands.UserInputError | ValidationError,
        ):
            return 'Invalid command input. Please check your arguments and try again.'
        if isinstance(original_error, asyncio.TimeoutError | aiohttp.ClientError | ExternalRequestError):
            return 'A network or external service error occurred. Please try again later.'
        return None

    @bot.event
    async def on_command_error(ctx, error):
        original_error = error.original if isinstance(error, commands.CommandInvokeError) else error

        user_msg = _handle_command_error_common(original_error)
        if user_msg:
            await safe_send(ctx, content=user_msg)
            log_level = logging.WARNING if not isinstance(original_error, commands.CommandNotFound) else logging.DEBUG
            logger.log(log_level, '%s | %s', type(original_error).__name__, format_context(ctx))
            return

        logger.error('Unhandled command error: %s | %s', original_error, format_context(ctx), exc_info=True)
        await safe_send(ctx, content='An internal error occurred while processing your command.')

    @bot.event
    async def on_application_command_error(interaction, error):
        original_error = error.original if isinstance(error, commands.CommandInvokeError) else error

        user_msg = _handle_command_error_common(original_error)
        if user_msg:
            await safe_send(interaction, content=user_msg, ephemeral=True)
            log_level = logging.WARNING if not isinstance(original_error, commands.CommandNotFound) else logging.DEBUG
            logger.log(log_level, '%s | %s', type(original_error).__name__, format_context(interaction))
            return

        logger.error(
            'Unhandled application command error: %s | %s', original_error, format_context(interaction), exc_info=True
        )
        await safe_send(
            interaction, content='An internal error occurred while processing your command.', ephemeral=True
        )

    # Close the shared HTTP session on real shutdown (not on transient gateway
    # disconnects). bot.close() is nextcord's canonical shutdown path.
    _default_close = bot.close

    async def _close_with_cleanup() -> None:
        from src.utils import http

        try:
            await http.aclose()
        except Exception as exc:
            logger.warning('Error closing shared HTTP session: %s', exc)
        try:
            await db.close()  # release PostgreSQL connections on real shutdown (audit L-14)
        except Exception as exc:
            logger.warning('Error closing database pool: %s', exc)
        await _default_close()

    bot.close = _close_with_cleanup  # type: ignore[method-assign]


def run_bot() -> None:
    load_dotenv()
    setup_logging()
    bot = build_bot()
    configure_bot_events(bot)

    logger.info('Starting VEKA Discord bot bootstrap')

    try:
        load_extensions(bot, EXTENSIONS)
        if DISCORD_TOKEN is None:
            raise SystemExit('DISCORD_TOKEN is not set. Check your .env file.')
        bot.run(DISCORD_TOKEN)
    except Exception as exc:
        logger.error(f'Failed to start bot: {exc}')
