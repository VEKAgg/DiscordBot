"""Community-neutral help, with separate local-manager and bot-operator capabilities."""

import logging
from types import SimpleNamespace

import nextcord
from nextcord.ext import commands

from src.core.runtime_state import runtime_state
from src.services.guild_modules_service import guild_modules_service
from src.services.operators import operators
from src.utils.embeds import info_embed
from src.utils.safety import _is_admin_user, safe_send, safe_slash_command

logger = logging.getLogger('VEKA.admin.help')

_GROUPS = (
    ('networking', 'Profiles and connections', '/profile setup · /profile view · /connect request · /connect list'),
    (
        'marketplace',
        'Classifieds',
        '/marketplace post · /marketplace submit · /marketplace browse · /marketplace view · /marketplace mylistings · /marketplace search · /marketplace withdraw · /marketplace bump',
    ),
    ('feeds', 'Resources', '/resource sources · /resource latest'),
    (
        'mentorship',
        'Mentorship',
        '/mentor register · /mentor list · /mentor request · /mentor accept · /mentor complete',
    ),
    ('portfolio', 'Portfolio', '/portfolio add · /portfolio list · /portfolio view · /portfolio search'),
    ('leveling', 'Leveling', '/level'),
    ('leaderboards', 'Leaderboards', '/leaderboard'),
    ('activity', 'Community activity', '/activity stats'),
)

_PEOPLE_TIPS = (
    ('mentorship', 'mentor list', 'Find available mentors in this server.'),
    ('networking', 'profile view', 'Choose someone you’ve met to see their profile, if they’ve made one.'),
    ('networking', 'connect list', 'Check your connection requests and accepted connections privately.'),
)


class Help(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def _has_slash_command(self, name: str, guild: nextcord.Guild | None) -> bool:
        return (
            self.bot.get_application_command_from_signature(name, guild=guild) is not None
            or self.bot.get_application_command_from_signature(name) is not None
        )

    async def _build_help_embed(self, interaction=None, command: str | None = None) -> nextcord.Embed:
        user = (getattr(interaction, 'author', None) or getattr(interaction, 'user', None)) if interaction else None
        guild = getattr(interaction, 'guild', None)
        if command:
            name = command.lower().lstrip('!/')
            found = self.bot.get_command(name)
            if found is None:
                found = next((c for c in self.bot.get_all_application_commands() if c.name == name), None)
            description = getattr(found, 'description', None) or getattr(found, 'help', None)
            return await info_embed(
                title=f'Help: {name[:80]}',
                description=description or 'Use /commands for available commands.',
                contributor_source=__name__,
                user=user,
                guild=guild,
            )
        embed = await info_embed(
            title='VEKA Bot Help',
            description='Tools for this community. Feature availability is controlled by its server managers.',
            contributor_source=__name__,
            footer=False,
        )
        enabled_modules = set()
        if guild:
            for module, _, _ in _GROUPS:
                if runtime_state.db_available and await guild_modules_service.enabled(guild.id, module) is True:
                    enabled_modules.add(module)

        start = ['Browse the channels you can see and join a conversation that interests you.'] if guild else []
        if runtime_state.db_available:
            if self._has_slash_command('privacy status', guild):
                start.append('`/privacy status` — See what the bot tracks about you and how to change it.')
        else:
            start.append('Some commands are temporarily unavailable.')
        start.append(
            ' · '.join(f'`/{name}`' for name in ('help', 'commands', 'ping') if self._has_slash_command(name, guild))
        )
        embed.add_field(name='Getting started', value='\n'.join(filter(None, start)), inline=False)
        if guild:
            if runtime_state.db_available:
                people = [
                    f'`/{name}` — {tip}'
                    for module, name, tip in _PEOPLE_TIPS
                    if module in enabled_modules and self._has_slash_command(name, guild)
                ]
                if people:
                    embed.add_field(name='Meet people', value='\n'.join(people), inline=False)
                for module, label, commands_text in _GROUPS:
                    if module in enabled_modules:
                        available = [
                            cmd for cmd in commands_text.split(' · ') if self._has_slash_command(cmd[1:], guild)
                        ]
                        if available:
                            embed.add_field(name=label, value=' · '.join(available), inline=False)
            permissions = getattr(user, 'guild_permissions', None)
            is_admin = _is_admin_user(user, guild)
            if is_admin or (permissions and permissions.manage_guild):
                embed.add_field(
                    name='Server management',
                    value='/setup · /memberinfo · /serverinfo · dashboard at https://veka.gg/dashboard',
                    inline=False,
                )
                if (
                    is_admin
                    and runtime_state.db_available
                    and self._has_slash_command('exportchat', guild)
                    and self._has_slash_command('exportstop', guild)
                    and await guild_modules_service.enabled(guild.id, 'export') is True
                ):
                    embed.add_field(
                        name='Scoped export',
                        value='/exportchat exports only channels you can read in this server; /exportstop stops your export.',
                        inline=False,
                    )
        if user is not None and operators.is_operator(user.id):
            embed.add_field(
                name='Bot operators',
                value='/admin reloadcog · !marketplace_queue · !marketplace_retry · !marketplace_sync',
                inline=False,
            )
        embed.set_footer(text='One network, many communities · veka.gg')
        return embed

    @commands.command(name='help')
    async def help_prefix(self, ctx, command: str | None = None):
        mini = SimpleNamespace(user=ctx.author, guild=ctx.guild)
        await safe_send(ctx, embed=await self._build_help_embed(mini, command))

    @nextcord.slash_command(name='help', description='Help for this community')
    @safe_slash_command()
    async def help_slash(self, interaction: nextcord.Interaction, command: str | None = None):
        await safe_send(interaction, embed=await self._build_help_embed(interaction, command), ephemeral=True)

    @nextcord.slash_command(name='commands', description='List available community commands')
    @safe_slash_command()
    async def commands_slash(self, interaction: nextcord.Interaction):
        await safe_send(interaction, embed=await self._build_help_embed(interaction), ephemeral=True)


def setup(bot):
    bot.add_cog(Help(bot))
