"""First-run notice: tell a server's admins what VEKA runs by default and how to turn it off."""

from __future__ import annotations

import logging

import nextcord
from nextcord.ext import commands

from src.core.lifecycle import spawn
from src.services import feature_notices
from src.services.guild_modules_service import guild_modules_service
from src.services.guild_settings_service import guild_settings_service

logger = logging.getLogger('VEKA.notices')

DM_ANNOUNCEMENTS_TEXT = (
    'Administrators can send an announcement to members by DM. Nothing is sent on its own. Members are included '
    'unless they stop, with the button in each message or /dms stop. VEKA also remembers who left for 90 days, so '
    'they can get one message, from the bot or from an administrator (/dmannounce left).'
)


class FeatureNotices(commands.Cog):
    """Features are on by default (owner decision 2026-12-13); this is the disclosure that goes with it."""

    def __init__(self, bot):
        self.bot = bot

    async def cog_ready(self):
        spawn(self._catch_up(), name='notices:catch-up')

    async def _catch_up(self):
        for guild in list(self.bot.guilds):
            try:
                await self.send_defaults(guild)
                await self.send_dm_announcements(guild)
            except Exception as exc:  # one server's failure must not stop the others
                logger.warning('Defaults notice failed for guild %s (%s)', guild.id, type(exc).__name__)

    @commands.Cog.listener()
    async def on_guild_join(self, guild):
        await self.send_defaults(guild)

    @commands.Cog.listener()
    async def on_interaction(self, interaction):
        await feature_notices.handle_off_button(interaction)

    async def send_dm_announcements(self, guild: nextcord.Guild) -> bool:
        """For servers that got the first-run notice before DM announcements existed."""
        notice = feature_notices.DM_ANNOUNCEMENTS_NOTICE
        if await feature_notices.already_sent(guild.id, notice):
            return False
        if not await guild_modules_service.enabled(guild.id, 'dm_announcements'):
            return False
        embed = nextcord.Embed(
            title='New in VEKA: DM announcements', description=DM_ANNOUNCEMENTS_TEXT, color=nextcord.Color.orange()
        )
        view = feature_notices.off_view(guild.id, [('dm_announcements', 'DM announcements')], 'announcements')
        return await feature_notices.notify_once(guild, notice, embed, view)

    async def send_defaults(self, guild: nextcord.Guild) -> bool:
        if await feature_notices.already_sent(guild.id, feature_notices.DEFAULTS_NOTICE):
            return False
        marketplace = self.bot.get_cog('Marketplace')
        channels: list = []
        if marketplace is not None and await guild_modules_service.enabled(guild.id, 'marketplace'):
            # The marketplace worker owns discovery; notices only read the cached bindings.
            for binding in await marketplace.sync.guild_bindings(guild.id):
                channel = guild.get_channel(int(binding['channel_id']))
                if (
                    channel is not None
                    and binding.get('enabled') is True
                    and binding.get('publication_enabled') is True
                ):
                    channels.append(channel)
        settings = await guild_settings_service.get_settings(guild.id)

        embed = nextcord.Embed(
            title=f'VEKA is running in {guild.name}',
            description=(
                'These features are on by default. Anyone with Manage Server can turn them off with the buttons '
                'below or in the dashboard, and turn them back on later.'
            ),
            color=nextcord.Color.orange(),
        )
        off: list[tuple[str, str]] = []
        if settings.presence_tracking_enabled:
            embed.add_field(
                name='Activity tracking',
                value=(
                    'Counts time in games, coding apps and streaming for server stats and leaderboards. '
                    'Members can opt out themselves with /privacy optout. Music is never tracked.'
                ),
                inline=False,
            )
            off.append(('presence_tracking_enabled', 'activity tracking'))
        if marketplace is not None and await guild_modules_service.enabled(guild.id, 'marketplace'):
            where = ', '.join(c.mention for c in channels[:10]) if channels else 'channels for buying and selling'
            embed.add_field(
                name='Marketplace pick-up',
                value=(
                    f'When someone posts something for sale in {where}, VEKA asks them, and only them, whether to '
                    'also show it on veka.gg. Nothing is shared unless they tap yes.'
                ),
                inline=False,
            )
            off.append(('marketplace', 'marketplace'))
        if settings.bump_reminder_enabled:
            embed.add_field(
                name='Daily bump reminder',
                value='A daily reminder to bump the server, posted in the commands channel once you choose one.',
                inline=False,
            )
            off.append(('bump_reminder_enabled', 'bump reminder'))
        dm_announcements = await guild_modules_service.enabled(guild.id, 'dm_announcements')
        if dm_announcements:
            embed.add_field(name='DM announcements', value=DM_ANNOUNCEMENTS_TEXT, inline=False)
            off.append(('dm_announcements', 'DM announcements'))
        if not off:
            return False
        sent = await feature_notices.notify_once(
            guild, feature_notices.DEFAULTS_NOTICE, embed, feature_notices.off_view(guild.id, off)
        )
        if sent:
            if dm_announcements:
                await feature_notices.mark_sent(guild.id, feature_notices.DM_ANNOUNCEMENTS_NOTICE, 'defaults_notice')
            for channel in channels:
                await feature_notices.mark_sent(guild.id, f'marketplace_channel:{channel.id}', 'defaults_notice')
        return sent


def setup(bot):
    bot.add_cog(FeatureNotices(bot))
