from datetime import UTC, datetime, timedelta
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import nextcord
import pytest

import src.cogs.marketplace.marketplace as marketplace_module
from src.cogs.marketplace.marketplace import Marketplace, submission_status
from src.utils.safety import DatabaseUnavailableError


def listing(**overrides):
    return {
        'id': 'MP100',
        'title': 'Example keyboard',
        'description': 'Details',
        'price': None,
        'currency': 'USD',
        'source': 'text',
        'audience': 'public',
        'status': 'active',
        'core_listing_id': '019a0000-0000-7000-8000-000000000004',
        'core_version': 1,
        'core_moderation': 'approved',
        'core_visible': True,
        'core_expires_at': None,
        'is_expired': False,
        'sync_status': 'sent',
        'sync_had_error': False,
        'sync_source_state': 'active',
        'sync_action': None,
        'image_missing': True,
        **overrides,
    }


@pytest.mark.parametrize(
    ('updates', 'expected', 'hint'),
    [
        ({'sync_status': 'pending'}, 'Waiting to sync', 'retry automatically'),
        ({'sync_status': 'pending', 'sync_had_error': True}, 'Sync delayed', 'retry automatically'),
        ({'sync_status': 'blocked'}, 'Sync unsuccessful', 'submit the same post again'),
        ({'sync_status': 'dead', 'source': 'command'}, 'Sync unsuccessful', 'server admin'),
        ({'sync_status': 'blocked', 'sync_source_state': 'deleted'}, 'Sync unsuccessful', 'server admin'),
        ({'sync_status': 'blocked', 'sync_action': 'withdraw'}, 'Sync unsuccessful', 'server admin'),
        ({'core_version': 0}, 'Waiting for VEKA status', 'Check back'),
        ({'core_moderation': 'pending'}, 'Awaiting VEKA review', 'No need to resubmit'),
        (
            {'audience': 'private', 'source': 'forum', 'core_moderation': 'pending'},
            'Private on VEKA',
            '/marketplace submit',
        ),
        ({'core_moderation': 'rejected', 'status': 'draft'}, 'Not approved', 'does not override'),
        ({'core_moderation': 'removed', 'status': 'removed'}, 'Removed by moderation', 'does not override'),
        ({'audience': 'community'}, 'Approved · not public on VEKA', 'Discord account linked'),
    ],
)
def test_status_has_a_next_step_without_claiming_publication(updates, expected, hint):
    label, next_step = submission_status(listing(**updates))
    assert label == expected and next_step and hint in next_step


@pytest.mark.parametrize(
    ('updates', 'linked'),
    [
        ({}, True),
        ({'status': 'reserved'}, True),
        ({'audience': 'community'}, False),
        ({'core_moderation': 'pending'}, False),
        ({'core_visible': False}, False),
        ({'sync_status': 'pending'}, False),
        ({'core_expires_at': datetime.now(UTC) - timedelta(seconds=1)}, False),
    ],
)
async def test_view_links_only_known_public_listings(monkeypatch, mock_bot, mock_interaction, updates, linked):
    cog = Marketplace(mock_bot)
    row = listing(discord_id=str(mock_interaction.user.id), **updates)
    monkeypatch.setattr(cog.ingestion, 'rows', AsyncMock(return_value=[row]))
    await unwrap(Marketplace.mp_view.callback)(cog, mock_interaction, 'MP100')
    reply = mock_interaction.response.send_message.call_args.kwargs
    assert reply['ephemeral']
    assert reply['embed'].url == ('https://veka.gg/marketplace/' + row['core_listing_id'] if linked else None)


@pytest.fixture
def submission(monkeypatch, mock_bot, mock_interaction, mock_db):
    cog = Marketplace(mock_bot)
    monkeypatch.setattr(marketplace_module, 'db', mock_db)
    monkeypatch.setattr(marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    monkeypatch.setattr(
        cog.sync,
        'binding',
        AsyncMock(
            return_value={
                'mode': 'forum',
                'policy_version': '1',
                'publication_enabled': True,
                'public_syndication_enabled': False,
            }
        ),
    )
    monkeypatch.setattr(cog.sync, 'has_pickup_optout', AsyncMock(return_value=False))
    save = AsyncMock(return_value='MP100')
    monkeypatch.setattr(cog.ingestion, 'save', save)
    mock_interaction.id = 200
    mock_interaction.response.defer = AsyncMock()
    return cog, save


def forum_post(interaction):
    channel = MagicMock(spec=nextcord.Thread)
    channel.id, channel.parent_id = 100, 101
    channel.parent = MagicMock(spec=nextcord.ForumChannel)
    channel.name = 'Example keyboard'
    channel.guild = interaction.guild
    channel.owner_id = interaction.user.id
    channel.archived = channel.locked = False
    channel.applied_tags = []
    channel.permissions_for.return_value = nextcord.Permissions(view_channel=True, read_message_history=True)
    channel.fetch_message = AsyncMock(
        return_value=SimpleNamespace(
            author=interaction.user,
            webhook_id=None,
            content='Details',
            attachments=[],
            edited_at=None,
        )
    )
    interaction.channel = channel
    return channel


@pytest.mark.parametrize('case', ['allowed', 'optout', 'wrong_owner', 'wrong_starter', 'no_history', 'locked'])
async def test_forum_manual_consent_recovers_without_bypassing_checks(submission, mock_interaction, case):
    cog, save = submission
    channel = forum_post(mock_interaction)
    if case == 'optout':
        cog.sync.has_pickup_optout.return_value = True
    elif case == 'wrong_owner':
        channel.owner_id += 1
    elif case == 'wrong_starter':
        channel.fetch_message.return_value.author = SimpleNamespace(id=654, bot=False)
    elif case == 'no_history':
        channel.permissions_for.return_value = nextcord.Permissions(view_channel=True)
    elif case == 'locked':
        channel.locked = True
    await unwrap(Marketplace.mp_submit.callback)(cog, mock_interaction, True, None, False)
    reply = mock_interaction.response.send_message.call_args.kwargs
    assert reply['ephemeral']
    if case != 'allowed':
        save.assert_not_awaited()
        assert 'queued' not in reply['content']
        return
    channel.fetch_message.assert_awaited_once_with(channel.id)
    saved = save.await_args.kwargs
    assert saved['channel_id'] == channel.parent_id and saved['message_id'] == channel.id
    assert saved['consent']['actor_discord_id'] == str(mock_interaction.user.id)
    assert saved['consent']['audience'] == 'community'
    assert '`MP100`' in reply['content'] and '/marketplace mylistings' in reply['content']


async def test_expired_prompt_explains_manual_recovery_without_saving(submission, mock_interaction):
    cog, save = submission
    await cog._answer_prompt(mock_interaction, 100, 'yes')
    reply = mock_interaction.response.send_message.call_args.kwargs
    assert reply['ephemeral'] and '/marketplace submit' in reply['content']
    save.assert_not_awaited()


async def test_prompt_confirmation_still_truthful_when_answer_marker_fails(submission, mock_interaction, mock_db):
    cog, save = submission
    channel = forum_post(mock_interaction)
    mock_interaction.guild.get_channel_or_thread.return_value = channel
    mock_db.fetch_one.return_value = {
        'guild_id': channel.guild.id,
        'author_id': channel.owner_id,
        'channel_id': channel.id,
        'answer': None,
        'source_kind': 'forum',
        'prompt_message_id': 555,
    }
    mock_db.execute.side_effect = DatabaseUnavailableError('offline after save')
    await cog._answer_prompt(mock_interaction, channel.id, 'yes')
    save.assert_awaited_once()
    reply = mock_interaction.response.send_message.call_args.kwargs
    assert reply['ephemeral'] and 'saved and queued' in reply['content']
