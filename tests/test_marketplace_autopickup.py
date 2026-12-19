from typing import Any, cast

"""Marketplace pick-up: channel names, prices, discovery and the per-post consent prompt."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import nextcord
import pytest

import src.cogs.marketplace.marketplace as marketplace_module
import src.services.feature_notices as feature_notices
from src.cogs.marketplace.marketplace import Marketplace, discovery_words, matches_discovery_terms
from src.services.marketplace_core import CoreError, MarketplaceSync
from src.utils.outbound import OutboundMessenger

# ---------------------------------------------------------------- name matching


@pytest.mark.parametrize(
    ('name', 'term', 'expected'),
    [
        ('#用品_ＢＵＹ-sell', 'buy-sell', True),
        ('buy_sell-uk', 'BUY-SELL', True),
        ('sell-buy', 'buy-sell', False),
        ('buy-and-sell', 'buy-sell', False),
        ('x-buy-seller', 'buy-sell', False),
        ('casual_Cafe\u0301', 'CAFÉ', True),
        ('#व्यापार-कोना', 'व्यापार', True),
        ('中古販売', '販売', False),
        ('market2', 'market', False),
        ('supermarket', 'market', False),
        ('random', '.*', False),
        ('market', 'market|swap', False),
    ],
)
def test_configured_terms_are_normalized_whole_words(name, term, expected):
    assert matches_discovery_terms(name, (discovery_words(term),)) is expected


# ---------------------------------------------------------------- price extraction


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('EUR 20', (20, 'EUR')),
        ('€20', (20, 'EUR')),
        ('£15.50', (15.5, 'GBP')),
        ('₹500', (500, 'INR')),
        ('20 GBP', (20, 'GBP')),
        ('$5', (5, 'USD')),
        ('Asking $20.', (20, 'USD')),
    ],
)
def test_prices_keep_their_currency(text, expected):
    assert Marketplace._price(text, '') == expected


def test_model_numbers_are_not_prices():
    assert Marketplace._price('RTX 4090', '') == (None, None)
    # A model number in the content must not turn a title without a price into one.
    assert Marketplace._price('Graphics card', 'RTX 4090 for gaming') == (None, None)


# ---------------------------------------------------------------- discovery


def _channel(spec, channel_id, name, *, allowed=True):
    channel = MagicMock(spec=spec)
    channel.id = channel_id
    channel.name = name
    channel.mention = f'<#{channel_id}>'
    channel.parent_id = None
    channel.permissions_for = MagicMock(
        return_value=nextcord.Permissions(
            view_channel=allowed, read_message_history=allowed, send_messages=allowed, send_messages_in_threads=allowed
        )
    )
    return channel


def _discoverable_guild():
    text = _channel(nextcord.TextChannel, 1, 'buy-sell')
    forum = _channel(nextcord.ForumChannel, 2, 'trading-post')
    voice = _channel(nextcord.VoiceChannel, 3, 'market')
    no_access = _channel(nextcord.TextChannel, 4, 'marketplace', allowed=False)
    return SimpleNamespace(id=77, me=MagicMock(), channels=[text, forum, voice, no_access])


def _discovery_cog(monkeypatch, mock_bot, *, configured=True):
    cog = Marketplace(mock_bot)
    monkeypatch.setattr(marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    monkeypatch.setattr(
        marketplace_module.guild_settings_service,
        'get_settings',
        AsyncMock(return_value=SimpleNamespace(marketplace_channel_id=None)),
    )
    cog.sync.client = SimpleNamespace(configured=configured)
    cog.sync.known = AsyncMock(return_value=False)
    cog.sync.has_pickup_optout = AsyncMock(return_value=False)
    cog.sync.discovery_terms = AsyncMock(return_value=('buy-sell', 'trading-post', 'market', 'marketplace'))
    cog.sync.register_channel = AsyncMock(return_value=True)
    cog.sync.refresh_bindings = AsyncMock()
    monkeypatch.setattr(feature_notices, 'already_sent', AsyncMock(return_value=True))
    monkeypatch.setattr(feature_notices, 'notify_once', AsyncMock(return_value=True))
    return cog


async def test_discover_skips_when_module_is_disabled(monkeypatch, mock_bot):
    cog = _discovery_cog(monkeypatch, mock_bot)
    monkeypatch.setattr(marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=False))
    assert await cog.discover(_discoverable_guild()) == []
    cog.sync.known.assert_not_awaited()
    cog.sync.register_channel.assert_not_awaited()


async def test_discover_skips_when_integration_is_unconfigured(monkeypatch, mock_bot):
    cog = _discovery_cog(monkeypatch, mock_bot, configured=False)
    assert await cog.discover(_discoverable_guild()) == []
    cog.sync.register_channel.assert_not_awaited()


async def test_discover_without_terms_only_connects_explicitly_configured_channel(monkeypatch, mock_bot):
    cog = _discovery_cog(monkeypatch, mock_bot)
    cog.sync.discovery_terms.return_value = ()
    guild = _discoverable_guild()
    guild.channels.append(_channel(nextcord.TextChannel, 5, 'lounge'))
    assert await cog.discover(guild) == []
    cog.sync.register_channel.assert_not_awaited()
    settings = AsyncMock(return_value=SimpleNamespace(marketplace_channel_id=5))
    monkeypatch.setattr(marketplace_module.guild_settings_service, 'get_settings', settings)
    assert [c.id for c in await cog.discover(guild)] == [5]
    cog.sync.register_channel.assert_awaited_once_with(77, 5, 'text', auto=True)


async def test_discover_events_use_current_cached_custom_terms(monkeypatch, mock_bot):
    cog = _discovery_cog(monkeypatch, mock_bot)
    guild = _discoverable_guild()
    arbitrary = _channel(nextcord.TextChannel, 5, 'spare-parts')
    arbitrary.guild = guild
    guild.channels.append(arbitrary)
    cog.sync.discovery_terms.return_value = ()
    await cog.on_guild_join(guild)
    await cog.on_guild_channel_create(arbitrary)
    cog.sync.register_channel.assert_not_awaited()
    cog.sync.discovery_terms.return_value = ('spare_parts',)
    await cog.on_guild_channel_update(arbitrary, arbitrary)
    cog.sync.register_channel.assert_awaited_once_with(77, 5, 'text', auto=True)


async def test_discover_registers_only_unknown_buy_and_sell_channels(monkeypatch, mock_bot):
    cog = _discovery_cog(monkeypatch, mock_bot)
    cog.sync.known = AsyncMock(side_effect=[False, True])
    created = await cog.discover(_discoverable_guild())
    assert [channel.id for channel in created] == [1]
    assert cog.sync.register_channel.await_args_list == [call(77, 1, 'text', auto=True)]
    cog.sync.refresh_bindings.assert_awaited_once()


async def test_discover_announces_each_new_channel_only_after_the_defaults_notice(monkeypatch, mock_bot):
    cog = _discovery_cog(monkeypatch, mock_bot)
    await cog.discover(_discoverable_guild())
    notices = [c.args[1] for c in cast(Any, feature_notices.notify_once).await_args_list]
    assert notices == ['marketplace_channel:1', 'marketplace_channel:2']

    cast(Any, feature_notices.notify_once).reset_mock()
    cog._discovery_retry.clear()
    monkeypatch.setattr(feature_notices, 'already_sent', AsyncMock(return_value=False))
    cog.sync.known = AsyncMock(return_value=False)
    cog.sync.has_pickup_optout = AsyncMock(return_value=False)
    await cog.discover(_discoverable_guild())
    cast(Any, feature_notices.notify_once).assert_not_awaited()


async def test_discover_refreshes_existing_core_binding_not_in_cache(monkeypatch, mock_bot):
    cog = _discovery_cog(monkeypatch, mock_bot)
    cog.sync.register_channel = AsyncMock(return_value=False)
    assert await cog.discover(_discoverable_guild()) == []
    cog.sync.refresh_bindings.assert_awaited_once()


async def test_discover_skips_pending_optout_and_continues_after_channel_error(monkeypatch, mock_bot):
    cog = _discovery_cog(monkeypatch, mock_bot)
    guild = _discoverable_guild()
    guild.channels.append(_channel(nextcord.TextChannel, 5, 'market'))
    cog.sync.has_pickup_optout = AsyncMock(side_effect=[True, False, False])
    cog.sync.register_channel = AsyncMock(side_effect=[CoreError(422, 'invalid_community'), True])
    assert [c.id for c in await cog.discover(guild)] == [5]
    assert cog.sync.register_channel.await_args_list == [
        call(77, 2, 'forum', auto=True),
        call(77, 5, 'text', auto=True),
    ]


async def test_discover_stops_after_a_core_error(monkeypatch, mock_bot):
    cog = _discovery_cog(monkeypatch, mock_bot)
    cog.sync.register_channel = AsyncMock(side_effect=CoreError(503, 'core_unavailable'))
    assert await cog.discover(_discoverable_guild()) == []
    assert cog.sync.register_channel.await_count == 1
    cog.sync.refresh_bindings.assert_not_awaited()
    cast(Any, feature_notices.notify_once).assert_not_awaited()


async def test_startup_core_outage_retries_in_worker_without_duplicate_discovery(monkeypatch):
    guild = _discoverable_guild()
    cog = _discovery_cog(monkeypatch, SimpleNamespace(guilds=[guild]))
    start = MagicMock()
    monkeypatch.setattr(cog.sync_loop, 'start', start)
    cog.sync = AsyncMock()
    cog.sync.client = SimpleNamespace(configured=True)

    async def check_policy_refreshed(_guild):
        cog.sync.refresh_communities.assert_awaited_once()

    discover = AsyncMock(side_effect=check_policy_refreshed)
    scan = AsyncMock()
    monkeypatch.setattr(cog, 'discover', discover)
    monkeypatch.setattr(cog, '_scan_initial_forums', scan)
    cog.sync.refresh_bindings.side_effect = [CoreError(503, 'core_unavailable'), None]
    cog.sync.deliver_one.return_value = False

    await cog.cog_ready()
    start.assert_called_once()
    cog.sync.refresh_bindings.assert_not_awaited()
    discover.assert_not_awaited()
    await cog.sync_loop()  # Core unavailable on the first worker tick.
    discover.assert_not_awaited()
    await cog.sync_loop()  # The next tick recovers without another cog_ready.
    await cog.sync_loop()
    assert cog.sync.refresh_bindings.await_count == 2
    discover.assert_awaited_once_with(guild)
    scan.assert_awaited_once()
    cog.sync.refresh_communities.assert_awaited_once()


# ---------------------------------------------------------------- consent prompt


def _message(guild, *, message_id=100, author_id=123, bot=False, webhook_id=None, content='Selling USD 20'):
    author = SimpleNamespace(id=author_id, bot=bot, mention=f'<@{author_id}>')
    channel = _channel(nextcord.TextChannel, 900, 'buy-sell')
    return SimpleNamespace(
        id=message_id,
        guild=guild,
        channel=channel,
        author=author,
        content=content,
        webhook_id=webhook_id,
        attachments=[],
    )


def _prompt_cog(monkeypatch, mock_bot, mock_db, *, binding=None):
    monkeypatch.setattr(marketplace_module, 'db', mock_db)
    monkeypatch.setattr(marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    cog = Marketplace(mock_bot)
    cog.sync.client = SimpleNamespace(configured=True)
    cog.sync.has_pickup_optout = AsyncMock(return_value=False)
    cog.sync.binding = AsyncMock(
        return_value=binding
        if binding is not None
        else {'mode': 'text', 'publication_enabled': True, 'public_syndication_enabled': False}
    )
    outcome = SimpleNamespace(ok=True, message=SimpleNamespace(id=555))
    send = AsyncMock(return_value=outcome)
    monkeypatch.setattr(marketplace_module.outbound, 'send', send)
    return cog, send


async def test_prompt_is_sent_at_most_once_per_message(monkeypatch, mock_bot, mock_db):
    cog, send = _prompt_cog(monkeypatch, mock_bot, mock_db)
    mock_db.fetchval = AsyncMock(side_effect=[100, None])
    message = _message(SimpleNamespace(id=77))
    await cog._prompt(message, 'text', 900)
    await cog._prompt(message, 'text', 900)
    assert send.await_count == 1
    mock_db.execute.assert_awaited_once()
    assert mock_db.execute.call_args.args[1:] == (100, 555)


@pytest.mark.parametrize(('bot', 'webhook_id'), [(True, None), (False, 1)])
async def test_prompt_skips_bots_and_webhooks(monkeypatch, mock_bot, mock_db, bot, webhook_id):
    cog, send = _prompt_cog(monkeypatch, mock_bot, mock_db)
    await cog._prompt(_message(SimpleNamespace(id=77), bot=bot, webhook_id=webhook_id), 'text', 900)
    mock_db.fetchval.assert_not_awaited()
    send.assert_not_awaited()


async def test_prompt_skips_a_binding_with_a_different_mode(monkeypatch, mock_bot, mock_db):
    cog, send = _prompt_cog(monkeypatch, mock_bot, mock_db, binding={'mode': 'forum'})
    await cog._prompt(_message(SimpleNamespace(id=77)), 'text', 900)
    mock_db.fetchval.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.parametrize('binding', [{'mode': 'text'}, {'mode': 'text', 'publication_enabled': False}])
async def test_prompt_requires_publication_flag(monkeypatch, mock_bot, mock_db, binding):
    cog, send = _prompt_cog(monkeypatch, mock_bot, mock_db, binding=binding)
    await cog.on_message(_message(SimpleNamespace(id=77)))
    mock_db.fetchval.assert_not_awaited()
    send.assert_not_awaited()


async def test_first_post_discovers_missing_market_binding_without_ingesting(monkeypatch, mock_bot, mock_db):
    cog, send = _prompt_cog(monkeypatch, mock_bot, mock_db)
    discovery = _discovery_cog(monkeypatch, mock_bot)
    cog.sync.known = discovery.sync.known
    cog.sync.discovery_terms = discovery.sync.discovery_terms
    cog.sync.register_channel = discovery.sync.register_channel
    cog.sync.refresh_bindings = discovery.sync.refresh_bindings
    cog.sync.binding.side_effect = [None, {'mode': 'text', 'publication_enabled': True}]
    save = AsyncMock()
    monkeypatch.setattr(cog.ingestion, 'save', save)
    mock_db.fetchval.return_value = 100
    message = _message(SimpleNamespace(id=77, me=MagicMock()))
    message.channel.name = 'market'
    await cog.on_message(message)
    cog.sync.register_channel.assert_awaited_once_with(77, 900, 'text', auto=True)
    send.assert_awaited_once()
    save.assert_not_awaited()


async def test_admin_bound_channel_does_not_require_a_discovery_term(monkeypatch, mock_bot, mock_db):
    cog, send = _prompt_cog(monkeypatch, mock_bot, mock_db)
    discover = AsyncMock()
    monkeypatch.setattr(cog, 'discover', discover)
    mock_db.fetchval.return_value = 100
    message = _message(SimpleNamespace(id=77))
    message.channel.name = 'lounge'
    await cog.on_message(message)
    discover.assert_not_awaited()
    send.assert_awaited_once()


async def test_same_seller_gets_distinct_prompts_with_real_outbound_dedupe(monkeypatch, mock_bot, mock_db):
    cog, _ = _prompt_cog(monkeypatch, mock_bot, mock_db)
    monkeypatch.setattr(marketplace_module, 'outbound', OutboundMessenger())
    mock_db.fetchval.side_effect = [100, 101]
    guild = SimpleNamespace(id=77)
    first, second = _message(guild), _message(guild, message_id=101)
    second.channel = first.channel
    first.channel.send = AsyncMock(side_effect=[SimpleNamespace(id=555), SimpleNamespace(id=556)])
    await cog.on_message(first)
    await cog.on_message(second)
    assert first.channel.send.await_count == 2
    assert mock_db.execute.call_args.args[1:] == (101, 556)


async def test_failed_prompt_send_releases_reservation(monkeypatch, mock_bot, mock_db):
    cog, send = _prompt_cog(monkeypatch, mock_bot, mock_db)
    mock_db.fetchval.return_value = 100
    send.return_value = SimpleNamespace(ok=False, message=None, status='forbidden')
    await cog.on_message(_message(SimpleNamespace(id=77)))
    sql, message_id = mock_db.execute.call_args.args
    assert 'DELETE FROM marketplace_consent_prompts' in sql and 'answer IS NULL' in sql
    assert message_id == 100


async def test_image_only_text_message_can_be_saved_after_consent(monkeypatch, mock_bot, mock_db):
    cog, _ = _prompt_cog(monkeypatch, mock_bot, mock_db)
    save = AsyncMock(return_value='MP100')
    monkeypatch.setattr(cog.ingestion, 'save', save)
    message = _message(SimpleNamespace(id=77), content='')
    message.edited_at = None
    message.attachments = [SimpleNamespace(content_type='image/jpeg')]
    assert await cog._submit_message(message, {'audience': 'community'}, pickup=True) == 'MP100'
    assert save.call_args.kwargs['title'] == 'Discord marketplace listing'


async def test_prompt_mention_is_limited_to_the_author(monkeypatch, mock_bot, mock_db):
    cog, send = _prompt_cog(monkeypatch, mock_bot, mock_db)
    mock_db.fetchval = AsyncMock(return_value=100)
    message = _message(SimpleNamespace(id=77))
    await cog._prompt(message, 'text', 900)
    mentions = send.call_args.kwargs['allowed_mentions']
    assert list(mentions.users) == [message.author]
    assert mentions.everyone is False and mentions.roles is False
    assert message.author.mention in send.call_args.kwargs['content']


# ---------------------------------------------------------------- button answers


def _interaction(mock_interaction, answer, message_id=100):
    mock_interaction.data = {'custom_id': f'mpc-own:{answer}:{message_id}'}
    mock_interaction.response.defer = AsyncMock()
    return mock_interaction


def _consent_row(mock_interaction, **changes):
    row = {
        'message_id': 100,
        'guild_id': mock_interaction.guild.id,
        'channel_id': 900,
        'author_id': mock_interaction.user.id,
        'source_kind': 'text',
        'prompt_message_id': 555,
        'answer': None,
    }
    row.update(changes)
    return row


async def test_consent_answer_from_someone_else_changes_nothing(monkeypatch, mock_bot, mock_db, mock_interaction):
    monkeypatch.setattr(marketplace_module, 'db', mock_db)
    monkeypatch.setattr(marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    mock_db.fetch_one = AsyncMock(return_value=_consent_row(mock_interaction, author_id=999))
    cog = Marketplace(mock_bot)
    cog._delete_prompt = AsyncMock()  # type: ignore[method-assign]
    await cog.on_interaction(_interaction(mock_interaction, 'yes'))
    assert (
        'Only the person who posted this can choose.'
        in mock_interaction.response.send_message.call_args.kwargs['content']
    )
    mock_interaction.response.defer.assert_not_awaited()
    mock_db.execute.assert_not_awaited()
    cog._delete_prompt.assert_not_awaited()


async def test_no_records_the_answer_and_deletes_the_prompt(monkeypatch, mock_bot, mock_db, mock_interaction):
    monkeypatch.setattr(marketplace_module, 'db', mock_db)
    monkeypatch.setattr(marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    mock_db.fetch_one = AsyncMock(return_value=_consent_row(mock_interaction))
    cog = Marketplace(mock_bot)
    cog._delete_prompt = AsyncMock()  # type: ignore[method-assign]
    channel = _channel(nextcord.TextChannel, 900, 'buy-sell')
    mock_interaction.guild.get_channel_or_thread = MagicMock(return_value=channel)
    await cog.on_interaction(_interaction(mock_interaction, 'no', 100))
    assert "answer='no'" in mock_db.execute.call_args.args[0]
    cog._delete_prompt.assert_awaited_once_with(channel, 555)
    assert 'did not submit your post' in mock_interaction.response.send_message.call_args.kwargs['content']


@pytest.mark.parametrize(('syndicated', 'audience'), [(True, 'public'), (False, 'community')])
async def test_yes_on_text_submits_with_the_binding_audience(
    monkeypatch, mock_bot, mock_db, mock_interaction, syndicated, audience
):
    monkeypatch.setattr(marketplace_module, 'db', mock_db)
    monkeypatch.setattr(marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    mock_db.fetch_one = AsyncMock(return_value=_consent_row(mock_interaction))
    cog = Marketplace(mock_bot)
    cog._delete_prompt = AsyncMock()  # type: ignore[method-assign]
    cog._submit_message = AsyncMock(return_value='MP100')  # type: ignore[method-assign]
    cog.ingestion.consent = MagicMock(side_effect=lambda _i, audience, _v: {'audience': audience})  # type: ignore[method-assign]
    cog.sync.client = SimpleNamespace(configured=True)
    cog.sync.has_pickup_optout = AsyncMock(return_value=False)
    cog.sync.binding = AsyncMock(
        return_value={
            'mode': 'text',
            'publication_enabled': True,
            'public_syndication_enabled': syndicated,
            'policy_version': '1',
        }
    )
    channel = _channel(nextcord.TextChannel, 900, 'buy-sell')
    channel.fetch_message = AsyncMock(return_value=SimpleNamespace(id=100, author=mock_interaction.user))
    mock_interaction.guild.get_channel_or_thread = MagicMock(return_value=channel)
    await cog.on_interaction(_interaction(mock_interaction, 'yes-public' if syndicated else 'yes', 100))
    message, consent = cog._submit_message.await_args.args
    assert message.id == 100 and consent == {'audience': audience}
    assert cog._submit_message.await_args.kwargs == {'pickup': True}
    assert "answer='yes'" in mock_db.execute.call_args.args[0]
    cog._delete_prompt.assert_awaited_once_with(channel, 555)
    reply = mock_interaction.response.send_message.call_args.kwargs
    assert reply['ephemeral'] and '`MP100`' in reply['content'] and '/marketplace mylistings' in reply['content']


async def test_yes_on_a_forum_thread_ingests_with_consent(monkeypatch, mock_bot, mock_db, mock_interaction):
    monkeypatch.setattr(marketplace_module, 'db', mock_db)
    monkeypatch.setattr(marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    mock_db.fetch_one = AsyncMock(return_value=_consent_row(mock_interaction, source_kind='forum', channel_id=901))
    cog = Marketplace(mock_bot)
    cog._delete_prompt = AsyncMock()  # type: ignore[method-assign]
    cog._ingest_forum_thread = AsyncMock(return_value='MP100')  # type: ignore[method-assign]
    cog.ingestion.consent = MagicMock(return_value={'audience': 'community'})  # type: ignore[method-assign]
    cog.sync.client = SimpleNamespace(configured=True)
    cog.sync.has_pickup_optout = AsyncMock(return_value=False)
    cog.sync.binding = AsyncMock(
        return_value={
            'mode': 'forum',
            'publication_enabled': True,
            'public_syndication_enabled': False,
            'policy_version': '1',
        }
    )
    thread = MagicMock(spec=nextcord.Thread)
    thread.id = 901
    thread.parent_id = 900
    mock_interaction.guild.get_channel_or_thread = MagicMock(return_value=thread)
    await cog.on_interaction(_interaction(mock_interaction, 'yes', 100))
    cog._ingest_forum_thread.assert_awaited_once_with(thread, consent={'audience': 'community'})
    assert cog.sync.binding.await_args.args == (mock_interaction.guild.id, 900)


@pytest.mark.parametrize(
    'blocked', ['expired', 'disabled', 'publication_off', 'pending_optout', 'public_off', 'save_failed']
)
async def test_yes_does_not_record_success_when_pickup_cannot_finish(
    monkeypatch, mock_bot, mock_db, mock_interaction, blocked
):
    monkeypatch.setattr(marketplace_module, 'db', mock_db)
    monkeypatch.setattr(
        marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=blocked != 'disabled')
    )
    mock_db.fetch_one.return_value = None if blocked == 'expired' else _consent_row(mock_interaction)
    cog = Marketplace(mock_bot)
    cog.sync.binding = AsyncMock(
        return_value={
            'mode': 'text',
            'publication_enabled': blocked != 'publication_off',
            'public_syndication_enabled': False,
            'policy_version': '1',
        }
    )
    cog.sync.has_pickup_optout = AsyncMock(return_value=blocked == 'pending_optout')
    save = AsyncMock(side_effect=ValueError('Media could not be saved.'))
    monkeypatch.setattr(cog, '_submit_message', save)
    channel = _channel(nextcord.TextChannel, 900, 'market')
    channel.fetch_message = AsyncMock(return_value=SimpleNamespace(author=mock_interaction.user))
    mock_interaction.guild.get_channel_or_thread = MagicMock(return_value=channel)
    await cog.on_interaction(_interaction(mock_interaction, 'yes-public' if blocked == 'public_off' else 'yes'))
    assert 'created_at >= now()' in mock_db.fetch_one.call_args.args[0]
    mock_db.execute.assert_not_awaited()
    assert save.await_count == (1 if blocked == 'save_failed' else 0)
    mock_interaction.response.send_message.assert_awaited_once()


async def test_answering_twice_is_refused(monkeypatch, mock_bot, mock_db, mock_interaction):
    monkeypatch.setattr(marketplace_module, 'db', mock_db)
    monkeypatch.setattr(marketplace_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    mock_db.fetch_one = AsyncMock(return_value=_consent_row(mock_interaction, answer='yes'))
    cog = Marketplace(mock_bot)
    cog._submit_message = AsyncMock()  # type: ignore[method-assign]
    await cog.on_interaction(_interaction(mock_interaction, 'yes', 100))
    assert '/marketplace mylistings' in mock_interaction.response.send_message.call_args.kwargs['content']
    mock_interaction.response.defer.assert_not_awaited()
    cog._submit_message.assert_not_awaited()


# ---------------------------------------------------------------- apply_requests


def _request_row(guild_id=77, channel_id=78, requested_at='2026-12-13T10:00:00+00:00', body='{"enabled": true}'):
    return {
        'guild_id': guild_id,
        'channel_id': channel_id,
        'mode': 'text',
        'body': body,
        'requested_at': requested_at,
    }


async def test_apply_requests_records_a_4xx_error_on_the_request(mock_db):
    sync = MarketplaceSync(MagicMock(), mock_db)
    mock_db.fetch = AsyncMock(return_value=[_request_row()])
    sync.register_channel = AsyncMock(side_effect=CoreError(422, 'invalid_community'))  # type: ignore[method-assign]
    sync.refresh_bindings = AsyncMock()  # type: ignore[method-assign]
    assert await sync.apply_requests() is False
    sql, guild_id, channel_id, error, requested_at = mock_db.execute.call_args.args
    assert 'applied_at = now()' in sql and 'requested_at = $4' in sql
    assert (guild_id, channel_id, error) == (77, 78, 'invalid_community')
    assert requested_at == '2026-12-13T10:00:00+00:00'


@pytest.mark.parametrize('status', [429, 503])
async def test_apply_requests_leaves_a_transient_request_pending_and_stops(mock_db, status):
    sync = MarketplaceSync(MagicMock(), mock_db)
    mock_db.fetch = AsyncMock(return_value=[_request_row(), _request_row(channel_id=79)])
    sync.register_channel = AsyncMock(side_effect=CoreError(status, 'core_unavailable', retry_after=60))  # type: ignore[method-assign]
    sync.refresh_bindings = AsyncMock()  # type: ignore[method-assign]
    assert await sync.apply_requests() is False
    assert await sync.apply_requests() is False  # Retry-After cooldown.
    assert sync.register_channel.await_count == 1
    mock_db.execute.assert_not_awaited()
    sync.refresh_bindings.assert_not_awaited()


async def test_apply_requests_only_settles_the_request_it_read(mock_db):
    sync = MarketplaceSync(MagicMock(), mock_db)
    row = _request_row()
    mock_db.fetch = AsyncMock(return_value=[row])
    sync.register_channel = AsyncMock(return_value=True)  # type: ignore[method-assign]
    sync.refresh_bindings = AsyncMock()  # type: ignore[method-assign]
    assert await sync.apply_requests() is True
    sql, *args = mock_db.execute.call_args.args
    assert 'requested_at = $4' in sql
    assert args[-1] == row['requested_at']
    sync.refresh_bindings.assert_awaited_once()
