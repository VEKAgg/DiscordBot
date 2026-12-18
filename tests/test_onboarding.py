"""Offline coverage for the newcomer path through the existing welcome and help cogs."""

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nextcord
import pytest

from src.cogs.admin.help import Help
from src.cogs.admin.welcome import Welcome
from src.core.runtime_state import runtime_state
from src.services.guild_settings_service import GuildSettings
from src.utils.safety import DatabaseUnavailableError


@pytest.fixture
def help_cog(mock_bot):
    for ext in ('admin.help', 'admin.basic', 'networking.networking', 'mentorship', 'privacy', 'rpg.rpg_manager'):
        mock_bot.load_extension(f'src.cogs.{ext}')
    return mock_bot.get_cog('Help')


def fields(embed):
    return {field.name: field.value for field in embed.fields}


async def test_help_and_commands_share_the_private_newcomer_guide(help_cog, mock_interaction):
    runtime_state.db_available = True
    mock_interaction.user.guild_permissions = nextcord.Permissions.none()
    for command in (Help.help_slash, Help.commands_slash):
        await command.callback(help_cog, mock_interaction)
        kwargs = mock_interaction.response.send_message.call_args.kwargs
        assert kwargs['ephemeral'] is True
        guide = fields(kwargs['embed'])
        assert 'channels you can see' in guide['Getting started']
        assert '`/privacy status`' in guide['Getting started']
        assert '`/mentor list`' in guide['Meet people']
        assert '`/profile view`' in guide['Meet people']
        assert '`/connect list`' in guide['Meet people']
        assert '/directory' not in str(guide)
        assert 'Server management' not in guide
        assert 'Scoped export' not in guide
        assert 'Bot operators' not in guide


async def test_help_filters_disabled_modules_and_unloaded_commands(help_cog, mock_interaction, monkeypatch):
    runtime_state.db_available = True
    mock_interaction.user.guild_permissions = nextcord.Permissions(manage_guild=True)
    help_cog.bot.load_extension('src.cogs.external.export')
    monkeypatch.setattr(
        'src.services.guild_modules_service.db.fetch_one',
        AsyncMock(return_value={'disabled': ['mentorship', 'leaderboards']}),
    )
    before_unload = fields(await help_cog._build_help_embed(mock_interaction))
    assert '/connect list' in before_unload['Meet people']
    assert '/mentor list' not in str(before_unload)
    assert '/leaderboard' not in str(before_unload)
    assert before_unload['Community activity'] == '/activity stats'
    assert 'Server management' in before_unload
    assert 'Scoped export' not in before_unload

    mock_interaction.user.guild_permissions = nextcord.Permissions(administrator=True)
    assert 'Scoped export' in fields(await help_cog._build_help_embed(mock_interaction))

    help_cog.bot.unload_extension('src.cogs.networking.networking')
    after_unload = fields(await help_cog._build_help_embed(mock_interaction))
    assert 'Meet people' not in after_unload
    assert 'Profiles and connections' not in after_unload


@pytest.mark.parametrize('db_available', [True, False])
async def test_prefix_help_still_works_without_known_module_state(help_cog, mock_context, monkeypatch, db_available):
    runtime_state.db_available = db_available
    mock_context.author.guild_permissions = nextcord.Permissions.none()
    fetch = AsyncMock(side_effect=DatabaseUnavailableError('unavailable'))
    monkeypatch.setattr('src.services.guild_modules_service.db.fetch_one', fetch)
    await Help.help_prefix.callback(help_cog, mock_context)
    guide = fields(mock_context.send.call_args.kwargs['embed'])
    assert 'Meet people' not in guide
    assert '`/commands`' in guide['Getting started']
    if not db_available:
        fetch.assert_not_awaited()
        assert 'temporarily unavailable' in guide['Getting started']
        assert '/privacy status' not in guide['Getting started']


async def test_help_in_dm_does_not_suggest_server_actions(help_cog, mock_user):
    runtime_state.db_available = True
    guide = fields(await help_cog._build_help_embed(SimpleNamespace(user=mock_user, guild=None)))
    assert 'Meet people' not in guide
    assert 'channels you can see' not in guide['Getting started']
    assert '`/privacy status`' in guide['Getting started']


@pytest.mark.parametrize('help_loaded', [True, False])
async def test_custom_welcome_keeps_template_and_outbound_delivery(
    mock_bot, mock_user, mock_guild, monkeypatch, help_loaded
):
    if help_loaded:
        mock_bot.load_extension('src.cogs.admin.help')
    cog = Welcome(mock_bot)
    mock_user.guild = mock_guild
    mock_user.mention = '<@123>'
    mock_user.default_avatar = SimpleNamespace(url='https://example.invalid/avatar.png')
    mock_guild.member_count = 23
    settings = GuildSettings(
        guild_id=mock_guild.id,
        welcome_channel_id=7,
        welcome_message_template='Hi {user}. You are member {member_count} at {server}! {custom}',
        welcome_card_enabled=False,
    )
    monkeypatch.setattr('src.cogs.admin.welcome.guild_settings_service.get_settings', AsyncMock(return_value=settings))
    outbound = SimpleNamespace(send=AsyncMock(), dm=AsyncMock())
    monkeypatch.setattr('src.cogs.admin.welcome.outbound', outbound)
    download = AsyncMock()
    monkeypatch.setattr(cog, '_download_asset', download)

    await cog.on_member_join(mock_user)

    mock_guild.get_channel.assert_called_once_with(7)
    outbound.send.assert_awaited_once()
    outbound.dm.assert_not_awaited()
    download.assert_not_awaited()
    args, kwargs = outbound.send.call_args
    assert args == (mock_guild.get_channel.return_value,)
    assert kwargs['kind'] == 'welcome'
    assert 'file' not in kwargs
    embed = kwargs['embed']
    assert embed.description == f'Hi <@123>. You are member 23 at {mock_guild.name}! {{custom}}'
    assert embed.footer.text == 'Member #23'
    assert ('New here?' in fields(embed)) is help_loaded
    if help_loaded:
        assert '`/help`' in fields(embed)['New here?']


async def test_welcome_preview_shows_the_same_help_path_privately(help_cog, mock_interaction, monkeypatch):
    cog = Welcome(help_cog.bot)
    mock_interaction.response.defer = AsyncMock()
    mock_interaction.user.default_avatar = SimpleNamespace(url='https://example.invalid/avatar.png')
    mock_interaction.guild.member_count = 23
    mock_interaction.guild.icon = None
    settings = GuildSettings(guild_id=mock_interaction.guild.id, welcome_message_template='A custom welcome.')
    monkeypatch.setattr('src.cogs.admin.welcome.guild_settings_service.get_settings', AsyncMock(return_value=settings))
    monkeypatch.setattr(cog, '_download_asset', AsyncMock(return_value=None))
    monkeypatch.setattr('src.utils.card_generator.generate_welcome_card', AsyncMock(return_value=BytesIO(b'png')))

    await Welcome.welcome_test.callback(cog, mock_interaction)

    mock_interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    kwargs = mock_interaction.followup.send.call_args.kwargs
    assert kwargs['ephemeral'] is True
    assert kwargs['embed'].description == 'A custom welcome.'
    assert '`/help`' in fields(kwargs['embed'])['New here?']
    assert kwargs['file'].filename == 'welcome_card.png'
