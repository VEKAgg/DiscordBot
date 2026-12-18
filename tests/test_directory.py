"""Directory command privacy, pagination and rendering regressions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.cogs.networking import networking
from src.core.module_checks import module_check
from src.core.runtime_state import runtime_state
from src.services.guild_modules_service import guild_modules_service
from src.utils.embed_limits import text_units
from src.utils.safety import AppPermissionDenied, DatabaseUnavailableError


@pytest.fixture
def run_search(mock_bot, mock_interaction, mock_db, monkeypatch):
    monkeypatch.setattr(networking, 'db', mock_db)
    monkeypatch.setattr('src.utils.footer.db', mock_db)
    monkeypatch.setattr(runtime_state, 'db_available', True)
    cog = networking.Networking(mock_bot)

    async def defer(*, ephemeral):
        assert ephemeral
        mock_interaction.response.is_done.return_value = True

    mock_interaction.response.defer = AsyncMock(side_effect=defer)
    mock_interaction.guild.members = []

    async def run(skill=None, timezone=None, page=1):
        await cog.directory_search.callback(cog, mock_interaction, skill, timezone, page)

    return run


@pytest.mark.parametrize('enabled,error', [(False, AppPermissionDenied), (None, DatabaseUnavailableError)])
async def test_directory_uses_global_networking_gate(mock_interaction, monkeypatch, enabled, error):
    mock_interaction.application_command = networking.Networking.directory_search
    gate = AsyncMock(return_value=enabled)
    monkeypatch.setattr(guild_modules_service, 'enabled', gate)
    with pytest.raises(error):
        await module_check(mock_interaction)
    gate.assert_awaited_once_with(mock_interaction.guild.id, 'networking')


@pytest.mark.parametrize('dm,skill', [(True, 'Python'), (False, '  ')])
async def test_directory_rejects_dm_and_blank_search(run_search, mock_interaction, mock_db, dm, skill):
    if dm:
        mock_interaction.guild = None
    await run_search(skill, '  ')
    mock_db.fetch.assert_not_awaited()
    mock_interaction.response.defer.assert_not_awaited()
    assert mock_interaction.response.send_message.call_args.kwargs['ephemeral'] is True


async def test_directory_scopes_query_and_bounds_page(run_search, mock_interaction, mock_db):
    long_text = '🙂' * 2000
    members = [
        SimpleNamespace(id=i, display_name=long_text, mention=f'<@{i}>', bot=False, pending=False) for i in range(1, 13)
    ]
    guild = mock_interaction.guild
    guild.members = [*members, SimpleNamespace(id=20, bot=True), SimpleNamespace(id=21, bot=False, pending=True)]
    guild.get_member.side_effect = {m.id: m for m in members[1:]}.get  # Member 1 left during the search.
    mock_db.fetch.return_value = [
        {'discord_id': str(m.id), 'title': long_text, 'skills': [long_text], 'timezone': long_text, 'bio': long_text}
        for m in members[:11]
    ]
    await run_search(' Python ', ' UTC ', 2)

    _, ids, skill, zone, limit, offset = mock_db.fetch.call_args.args
    assert (ids, skill, zone, limit, offset) == ([str(m.id) for m in members], 'Python', 'UTC', 11, 10)
    reply = mock_interaction.followup.send.call_args.kwargs
    assert reply['ephemeral'] is True
    embed = reply['embed']
    assert len(embed.fields) == 9
    assert 'Showing 9 members' in embed.description
    assert all(text in embed.description for text in ('page:3', '/profile view', '/connect request'))
    assert all('<@1>' not in field.value and '<@11>' not in field.value for field in embed.fields)
    total = sum(
        text_units(text or '') for text in (embed.title, embed.description, embed.author.name, embed.footer.text)
    )
    for field in embed.fields:
        assert text_units(field.name) <= 256 and text_units(field.value) <= 1024
        total += text_units(field.name) + text_units(field.value)
    assert total <= 6000


@pytest.mark.parametrize('page,message', [(1, 'Try a different skill or timezone'), (3, 'Try `page:1`')])
async def test_directory_empty_pages_are_private(run_search, mock_db, mock_interaction, page, message):
    await run_search('Python', page=page)
    mock_db.fetch.assert_not_awaited()
    reply = mock_interaction.followup.send.call_args.kwargs
    assert reply['ephemeral'] is True and message in reply['embed'].description


async def test_directory_query_failure_is_private(run_search, mock_db, mock_interaction):
    mock_interaction.guild.members = [SimpleNamespace(id=1, bot=False, pending=False)]
    mock_db.fetch.side_effect = DatabaseUnavailableError('unavailable')
    await run_search(timezone='UTC')
    assert mock_interaction.followup.send.call_args.kwargs['ephemeral'] is True
