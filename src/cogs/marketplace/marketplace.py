"""Discord marketplace submissions and a private, core-authorized local projection."""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import nextcord
from nextcord.ext import commands, tasks

from src.core.lifecycle import spawn
from src.database.database import db
from src.services import feature_notices
from src.services.guild_modules_service import guild_modules_service
from src.services.guild_settings_service import guild_settings_service
from src.services.marketplace_core import CoreError, configured_sync
from src.services.marketplace_images import image_store
from src.services.marketplace_ingestion import MarketplaceIngestion
from src.services.marketplace_service import validate_price
from src.utils.embed_limits import clip_text
from src.utils.outbound import outbound
from src.utils.safety import DatabaseUnavailableError, bot_operator_only, safe_command, safe_send, safe_slash_command
from src.utils.security import rate_limit
from src.utils.ttlcache import TTLDict

logger = logging.getLogger('VEKA.marketplace')

# ISO codes core accepts (settings.Currencies), plus the symbols people type.
CURRENCY_CODES = 'AED|AUD|CAD|CHF|EGP|EUR|GBP|INR|MYR|PKR|QAR|SAR|SGD|USD|ZAR'
CURRENCY_SYMBOLS = {'$': 'USD', '€': 'EUR', '£': 'GBP', '₹': 'INR'}
PROMPT_PREFIX = 'mpc-own:'  # Only prompts displaying the ownership declaration can grant consent.
PROMPT_MINUTES = 30
CHECK_SUBMISSION = 'Check `/marketplace mylistings` here for its status.'
RESUBMIT_POST = 'Use `/marketplace submit` in your original marketplace channel or forum post.'
PUBLIC_OPTION = 'Allow anyone on VEKA to see it if published (default: not public)'


def submission_queued(listing_id: str) -> str:
    return (
        f'Submission `{listing_id}` saved and queued to sync with VEKA. '
        f'This does not confirm approval or publication. {CHECK_SUBMISSION}'
    )


def website_visible(row) -> bool:
    expires = row['core_expires_at']
    return (
        row['sync_status'] in (None, 'sent')
        and row['status'] in {'active', 'reserved'}
        and row['core_moderation'] == 'approved'
        and row['audience'] == 'public'
        and row['core_visible']
        and not row['is_expired']
        and (expires is None or expires > datetime.now(UTC))
    )


def submission_status(row) -> tuple[str, str | None]:
    sync_status = row['sync_status']
    state, moderation = row['status'], row['core_moderation']
    if sync_status == 'pending':
        return (
            'Sync delayed' if row['sync_had_error'] else 'Waiting to sync',
            'The bot will retry automatically. Check back here rather than submitting again.',
        )
    if sync_status in {'blocked', 'dead'}:
        if row['sync_source_state'] == 'active' and not row['sync_action'] and row['source'] in {'forum', 'text'}:
            return (
                'Sync unsuccessful',
                f'Check the original post and its images, then submit the same post again. {RESUBMIT_POST} '
                'If it still fails, ask a server admin for help with the listing ID.',
            )
        return 'Sync unsuccessful', 'Ask a server admin for help with the listing ID before creating another listing.'
    if (
        state in {'sold', 'withdrawn', 'expired', 'archived'}
        or row['is_expired']
        or (row['core_expires_at'] is not None and row['core_expires_at'] <= datetime.now(UTC))
    ):
        if state in {'sold', 'withdrawn', 'archived'}:
            return state.capitalize(), None
        return 'Expired', None
    if moderation in {'rejected', 'removed'}:
        return 'Not approved' if moderation == 'rejected' else 'Removed by moderation', (
            'Ask a VEKA moderator for help with this listing. Resubmitting does not override a decision.'
        )
    if state == 'pending_review' or (sync_status == 'sent' and not row['core_version']):
        return 'Waiting for VEKA status', 'Check back here after sync finishes.'
    if row['audience'] == 'private' and row['source'] in {'forum', 'text'}:
        return 'Private on VEKA', (
            f'It isn’t shared. You can give consent again if your post is still active. {RESUBMIT_POST}'
        )
    if moderation == 'pending':
        return 'Awaiting VEKA review', (
            'No need to resubmit. Check back here, or sign in to VEKA with this Discord account linked and open Your listings.'
        )
    if website_visible(row):
        return 'Public on VEKA (last sync)', None
    if moderation == 'approved':
        return 'Approved · not public on VEKA', (
            'For your website copy, sign in to VEKA with this Discord account linked and open Your listings.'
        )
    return state.replace('_', ' ').capitalize(), None


def discovery_words(text: str) -> tuple[str, ...]:
    normalized = unicodedata.normalize('NFKC', text).casefold()
    # Keep Unicode letters, combining marks and numbers. Punctuation (including Discord's
    # hyphens and underscores) separates words; a multi-word term matches only as a phrase.
    return tuple(''.join(c if unicodedata.category(c)[0] in 'LMN' else ' ' for c in normalized).split())


def matches_discovery_terms(name: str, terms: tuple[tuple[str, ...], ...]) -> bool:
    words = discovery_words(name)
    return any(
        words[start : start + len(term)] == term
        for term in terms
        if term
        for start in range(len(words) - len(term) + 1)
    )


class Marketplace(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.sync = configured_sync()
        self.ingestion = MarketplaceIngestion(self.sync)
        self._ticks = 0
        self._initial_discovery_done = False
        self._observation_lock = asyncio.Lock()
        self._answer_locks = [asyncio.Lock() for _ in range(64)]
        self._discovery_retry = TTLDict[int, bool](ttl=60)

    @nextcord.slash_command(name='marketplace', description='Community classifieds and explicit submissions')
    async def marketplace(self, interaction: nextcord.Interaction):
        await safe_send(
            interaction,
            content=(
                'Use `/marketplace submit` for a Discord post or `/marketplace post` for a new listing. '
                'Track it with `/marketplace mylistings`. VEKA applies channel sharing rules and moderation before publication.'
            ),
            ephemeral=True,
        )

    async def cog_ready(self):
        if not self.sync.client.configured:
            logger.warning('Marketplace core integration is unconfigured; submission/publication disabled')
            return
        if not self.sync_loop.is_running():
            self.sync_loop.start()

    async def _scan_initial_forums(self):
        # Bounded discovery only in bound forums. Known sources are reconciled separately.
        remaining = 100
        for guild in self.bot.guilds:
            for forum in (c for c in guild.channels if isinstance(c, nextcord.ForumChannel)):
                if not await self.sync.binding(guild.id, forum.id):
                    continue
                for thread in forum.threads:
                    if remaining <= 0:
                        return
                    await self._ingest_forum_thread(thread)
                    remaining -= 1

    def cog_unload(self):
        self.sync_loop.cancel()
        if self.sync.client.session is not None:
            spawn(self.sync.client.close(), name='marketplace:close')

    @tasks.loop(seconds=10)
    async def sync_loop(self):
        tick = self._ticks
        self._ticks += 1
        try:
            await self.sync.apply_requests()
            initial = not self._initial_discovery_done
            if initial or tick % 6 == 0:
                await self.sync.refresh_bindings()
            if initial or tick % 30 == 0:
                # Refresh discovery policy before scanning. On failure use the last valid cache (or no terms).
                try:
                    await self.sync.refresh_communities()
                except CoreError as exc:
                    logger.warning('Marketplace community settings unavailable (%s); using cached settings', exc.code)
                for guild in self.bot.guilds:
                    await self.discover(guild)
                self._initial_discovery_done = True
                if initial:
                    await self._scan_initial_forums()
            for _ in range(3):
                if not await self.sync.deliver_one():
                    break
            if tick % 30 == 0:
                await self.sync.reconcile()
                await self._reconcile_discord()
                await self._expire_prompts()
            async with asyncio.timeout(240):
                await self.sync.poll_events(self._deliver_event)
        except CoreError as exc:
            logger.warning('Marketplace integration unavailable (%s); durable work retained', exc.code)
        except Exception as exc:
            logger.warning('Marketplace worker failed (%s); durable work retained', type(exc).__name__)

    @staticmethod
    def _forum_price(name: str, content: str) -> Decimal | None:
        amount, _ = Marketplace._price(name, content)
        return amount

    @staticmethod
    def _price(name: str, content: str):
        # Dollar signs mean USD; INR/AED must be explicit. Never guess model numbers.
        codes = CURRENCY_CODES
        pattern = (
            rf'(?:(?<!\w)({codes})\s*|([$€£₹])\s*)([0-9]+(?:,[0-9]{{3}})*(?:\.[0-9]{{1,2}})?)(?![0-9]|[.,][0-9]|[eE][+-]?[0-9])'
            rf'|(?<![0-9A-Za-z.,])([0-9]+(?:,[0-9]{{3}})*(?:\.[0-9]{{1,2}})?)\s*((?:{codes})\b|[$€£₹])'
        )
        match = re.search(pattern, name, re.I) or re.search(pattern, content, re.I)
        if not match:
            return None, None
        raw = match.group(3) or match.group(4)
        token = match.group(1) or match.group(2) or match.group(5) or '$'
        currency = CURRENCY_SYMBOLS.get(token, token.upper())
        try:
            return validate_price(raw.replace(',', '')), currency
        except ValueError:
            return None, None

    async def _ingest_forum_thread(self, thread, consent=None):
        async with self._observation_lock:
            if not await guild_modules_service.enabled(thread.guild.id, 'marketplace'):
                return
            binding = await self.sync.binding(thread.guild.id, thread.parent_id)
            if consent and (
                not self._can_offer_pickup(binding, 'forum')
                or await self.sync.has_pickup_optout(
                    thread.guild.id, thread.parent_id, public=consent['audience'] == 'public'
                )
            ):
                raise ValueError('Marketplace pick-up is unavailable for this channel.')
            if not binding or binding['mode'] != 'forum':
                return
            if await db.fetchval('SELECT 1 FROM marketplace_core_publications WHERE message_id=$1', thread.id):
                return
            listing_id = f'MP{thread.id}'
            if thread.archived or thread.locked:
                await self.ingestion.source_state(listing_id, 'archived' if thread.archived else 'locked')
                return
            try:
                starter = await thread.fetch_message(thread.id)
                if starter.author.bot or starter.webhook_id is not None or thread.owner_id is None:
                    return
                if consent and str(starter.author.id) != consent['actor_discord_id']:
                    return
                tags = {str(tag.id) for tag in thread.applied_tags}
                category = next(
                    (m['category_id'] for m in binding.get('tag_categories', []) if m['tag_id'] in tags),
                    binding.get('default_category_id'),
                )
                price, currency = self._price(thread.name, starter.content)
                return await self.ingestion.save(
                    guild_id=thread.guild.id,
                    channel_id=thread.parent_id,
                    message_id=thread.id,
                    author_id=starter.author.id,
                    source_kind='forum',
                    title=thread.name[:100],
                    description=starter.content,
                    price=price,
                    currency=currency,
                    category_id=category,
                    attachments=starter.attachments,
                    edited_at=starter.edited_at,
                    **({'consent': consent} if consent else {}),
                )
            except nextcord.NotFound:
                await self.ingestion.source_state(listing_id, 'deleted')
                if consent:
                    raise
            except (nextcord.Forbidden, ValueError):
                if consent:
                    # A failed manual attempt (e.g. stale consent or disallowed audience) is not a source edit.
                    raise
                # Passive reconciliation must hide a source it can no longer capture.
                await self.ingestion.source_state(listing_id, 'unavailable')

    async def _refresh_source(self, source):
        guild = self.bot.get_guild(source['guild_id'])
        if guild is None:
            await self.ingestion.source_state(source['listing_id'], 'unavailable')
            return
        try:
            if source['source'] == 'forum':
                thread = guild.get_thread(source['message_id']) or await guild.fetch_channel(source['message_id'])
                if isinstance(thread, nextcord.Thread):
                    await self._ingest_forum_thread(thread)
            elif source['source'] == 'text':
                channel = guild.get_channel(source['channel_id'])
                if not isinstance(channel, nextcord.TextChannel):
                    await self.ingestion.source_state(source['listing_id'], 'unavailable')
                    return
                message = await channel.fetch_message(source['message_id'])
                await self._submit_message(message, consent=None)
        except nextcord.NotFound:
            await self.ingestion.source_state(source['listing_id'], 'deleted')
        except (nextcord.Forbidden, ValueError):
            await self.ingestion.source_state(source['listing_id'], 'unavailable')

    async def _reconcile_discord(self):
        marker = await db.fetchval('SELECT discord_cursor FROM marketplace_core_consumer WHERE id=TRUE')
        sources = await db.fetch(
            'SELECT s.*,l.source FROM marketplace_core_sources s JOIN marketplace_listings l ON l.id=s.listing_id '
            "WHERE s.listing_id>$1 AND l.source IN ('forum','text') AND NOT s.tombstone ORDER BY s.listing_id LIMIT 25",
            marker,
        )
        for source in sources:
            await self._refresh_source(source)
            await db.execute(
                'UPDATE marketplace_core_consumer SET discord_cursor=$1 WHERE id=TRUE', source['listing_id']
            )
        if len(sources) < 25:
            await db.execute("UPDATE marketplace_core_consumer SET discord_cursor='' WHERE id=TRUE")

    @commands.Cog.listener()
    async def on_thread_create(self, thread):
        if isinstance(thread.parent, nextcord.ForumChannel):
            try:
                starter = await thread.fetch_message(thread.id)
            except nextcord.HTTPException:
                return
            await self._prompt(starter, 'forum', thread.parent_id)
        await self._ingest_forum_thread(thread)

    # Pick-up -------------------------------------------------------------------------------

    def _candidates(self, guild, configured: int | None, terms: tuple[tuple[str, ...], ...], only=None):
        me = guild.me
        for channel in guild.channels if only is None else (only,):
            if not isinstance(channel, (nextcord.TextChannel, nextcord.ForumChannel)):
                continue
            if channel.id != configured and not matches_discovery_terms(channel.name, terms):
                continue
            perms = channel.permissions_for(me) if me else None
            if (
                perms
                and perms.view_channel
                and perms.read_message_history
                and perms.send_messages
                and (not isinstance(channel, nextcord.ForumChannel) or perms.send_messages_in_threads)
            ):
                yield channel

    async def discover(self, guild, *, announce: bool = True, only=None) -> list:
        """Connect the server's buying-and-selling channels (on by default) and tell its admins.

        A channel core already knows is never touched: an admin may have turned it off."""
        if not self.sync.client.configured or not await guild_modules_service.enabled(guild.id, 'marketplace'):
            return []
        settings = await guild_settings_service.get_settings(guild.id)
        terms = tuple(map(discovery_words, await self.sync.discovery_terms()))
        created = []
        registered = False
        for channel in self._candidates(guild, settings.marketplace_channel_id, terms, only):
            if channel.id in self._discovery_retry or await self.sync.known(guild.id, channel.id):
                continue
            if await self.sync.has_pickup_optout(guild.id, channel.id):
                continue
            if channel.id in self._discovery_retry:
                continue
            self._discovery_retry[channel.id] = True
            mode = 'forum' if isinstance(channel, nextcord.ForumChannel) else 'text'
            try:
                if await self.sync.register_channel(guild.id, channel.id, mode, auto=True):
                    created.append(channel)
                registered = True  # An existing binding may just be missing from the local cache.
            except CoreError as exc:
                logger.warning(
                    'Marketplace binding failed for guild %s channel %s (%s)', guild.id, channel.id, exc.code
                )
                if exc.status in {401, 403, 429} or exc.status >= 500:
                    break
        if registered:
            await self.sync.refresh_bindings()
            # Before the first-run notice, that notice lists every channel; afterwards each new one gets its own.
            if announce and await feature_notices.already_sent(guild.id, feature_notices.DEFAULTS_NOTICE):
                for channel in created:
                    await feature_notices.notify_once(
                        guild,
                        f'marketplace_channel:{channel.id}',
                        self.channel_notice([channel]),
                        feature_notices.off_view(guild.id, [('marketplace', 'marketplace')], 'marketplace'),
                    )
        return created

    @staticmethod
    def channel_notice(channels) -> nextcord.Embed:
        names = ', '.join(c.mention for c in channels)
        embed = nextcord.Embed(
            title='VEKA marketplace pick-up is on',
            description=(
                f'When someone posts something for sale in {names}, VEKA asks them, and only them, whether to '
                'also show it on veka.gg. Nothing is shared unless they tap yes, and deleting their post removes it.'
            ),
            color=nextcord.Color.orange(),
        )
        embed.add_field(
            name='Turn it off',
            value=(
                'Per channel on the Marketplace page of the dashboard, or for the whole server with the button below.'
            ),
            inline=False,
        )
        return embed

    async def looks_like_listing(self, message) -> bool:
        if any((a.content_type or '').startswith('image/') for a in message.attachments):
            return True
        first = message.content.splitlines()[0] if message.content else ''
        return self._price(first, message.content)[0] is not None

    @staticmethod
    def _can_offer_pickup(binding, kind: str) -> bool:
        return bool(binding and binding['mode'] == kind and binding.get('publication_enabled') is True)

    async def _prompt(self, message, kind: str, binding_channel_id: int):
        """Ask for consent once per post; persist only delivery metadata, not the post."""
        if (
            not self.sync.client.configured
            or message.guild is None
            or message.author.bot
            or message.webhook_id is not None
        ):
            return
        guild_id = message.guild.id
        if not await guild_modules_service.enabled(guild_id, 'marketplace'):
            return
        try:
            binding = await self.sync.binding(guild_id, binding_channel_id)
            if binding is None:
                channel = message.channel if kind == 'text' else message.channel.parent
                if isinstance(channel, (nextcord.TextChannel, nextcord.ForumChannel)):
                    await self.discover(message.guild, only=channel)
                    binding = await self.sync.binding(guild_id, binding_channel_id)
        except CoreError as exc:
            logger.warning(
                'Marketplace binding unavailable for guild %s channel %s (%s)', guild_id, binding_channel_id, exc.code
            )
            return
        if not self._can_offer_pickup(binding, kind):
            return
        public = binding.get('public_syndication_enabled') is True
        if await self.sync.has_pickup_optout(guild_id, binding_channel_id, public=public):
            return
        inserted = await db.fetchval(
            'INSERT INTO marketplace_consent_prompts (message_id, guild_id, channel_id, author_id, source_kind) '
            'VALUES ($1, $2, $3, $4, $5) ON CONFLICT (message_id) DO NOTHING RETURNING message_id',
            message.id,
            message.guild.id,
            message.channel.id,
            message.author.id,
            kind,
        )
        if not inserted:
            return
        yes = 'yes-public' if public else 'yes'
        view = nextcord.ui.View(timeout=None)
        view.add_item(
            nextcord.ui.Button(
                label='Yes, submit to VEKA',
                style=nextcord.ButtonStyle.success,
                custom_id=f'{PROMPT_PREFIX}{yes}:{message.id}',
            )
        )
        view.add_item(
            nextcord.ui.Button(
                label='No thanks', style=nextcord.ButtonStyle.secondary, custom_id=f'{PROMPT_PREFIX}no:{message.id}'
            )
        )
        audience = 'It may be published for anyone on VEKA.' if public else 'This does not make it public on VEKA.'
        outcome = await outbound.send(
            message.channel,
            kind='marketplace_consent',
            dedupe_key=f'marketplace_consent:{message.id}',
            guild_id=guild_id,
            content=(
                f'{message.author.mention}, submit this post to VEKA? {audience} '
                'By selecting Yes, you confirm: “I own this item.” '
                f'Only you can consent. This prompt expires in {PROMPT_MINUTES} minutes.'
            ),
            view=view,
            allowed_mentions=nextcord.AllowedMentions(everyone=False, roles=False, users=[message.author]),
            essential=True,
        )
        if outcome.ok and outcome.message is not None:
            await db.execute(
                'UPDATE marketplace_consent_prompts SET prompt_message_id=$2 WHERE message_id=$1',
                message.id,
                outcome.message.id,
            )
        else:
            logger.warning(
                'Marketplace prompt not sent in guild %s channel %s (%s)', guild_id, binding_channel_id, outcome.status
            )
            await db.execute(
                'DELETE FROM marketplace_consent_prompts WHERE message_id=$1 AND prompt_message_id IS NULL AND answer IS NULL',
                message.id,
            )

    async def _delete_prompt(self, channel, prompt_message_id: int | None):
        if channel is None or prompt_message_id is None:
            return
        try:
            await channel.get_partial_message(prompt_message_id).delete()
        except (nextcord.NotFound, nextcord.Forbidden, nextcord.HTTPException):
            pass

    async def _expire_prompts(self):
        rows = await db.fetch(
            'SELECT message_id, guild_id, channel_id, prompt_message_id FROM marketplace_consent_prompts '
            f"WHERE answer IS NULL AND prompt_message_id IS NOT NULL AND created_at < now() - interval '{PROMPT_MINUTES} minutes' "
            'ORDER BY created_at LIMIT 25'
        )
        for row in rows:
            guild = self.bot.get_guild(row['guild_id'])
            channel = guild.get_channel_or_thread(row['channel_id']) if guild else None
            await self._delete_prompt(channel, row['prompt_message_id'])
            await db.execute(
                'UPDATE marketplace_consent_prompts SET prompt_message_id=NULL WHERE message_id=$1', row['message_id']
            )

    @commands.Cog.listener()
    async def on_interaction(self, interaction):
        data: dict = dict(interaction.data or {})
        custom_id = str(data.get('custom_id', ''))
        if not custom_id.startswith(PROMPT_PREFIX):
            return
        try:
            _, answer, raw = custom_id.split(':')
            message_id = int(raw)
        except ValueError:
            return
        if answer not in {'yes', 'yes-public', 'no'}:
            return
        async with self._answer_locks[message_id % len(self._answer_locks)]:
            try:
                await self._answer_prompt(interaction, message_id, answer)
            except (DatabaseUnavailableError, CoreError):
                await safe_send(
                    interaction, content='Marketplace is temporarily unavailable. Please try again.', ephemeral=True
                )

    async def _answer_prompt(self, interaction, message_id: int, answer: str):
        guild = interaction.guild
        row = await db.fetch_one(
            'SELECT * FROM marketplace_consent_prompts WHERE message_id=$1 '
            f"AND created_at >= now() - interval '{PROMPT_MINUTES} minutes'",
            message_id,
        )
        if row is None or guild is None or guild.id != row['guild_id']:
            await interaction.response.send_message(
                content=f'This prompt is no longer available. {RESUBMIT_POST}',
                ephemeral=True,
            )
            return
        if interaction.user.id != row['author_id']:
            await interaction.response.send_message(
                content='Only the person who posted this can choose.', ephemeral=True
            )
            return
        if row['answer'] is not None:
            await interaction.response.send_message(
                content=f'You already answered this prompt. {CHECK_SUBMISSION}', ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        channel = guild.get_channel_or_thread(row['channel_id'])
        if answer == 'no':
            await db.execute(
                "UPDATE marketplace_consent_prompts SET answer='no', answered_at=now() WHERE message_id=$1", message_id
            )
            await self._delete_prompt(channel, row['prompt_message_id'])
            await safe_send(
                interaction, content=f'This prompt did not submit your post. {CHECK_SUBMISSION}', ephemeral=True
            )
            return
        try:
            if channel is None:
                raise ValueError('That post is no longer available.')
            binding_channel = channel.parent_id if row['source_kind'] == 'forum' else channel.id
            binding = await self.sync.binding(guild.id, binding_channel)
            audience = 'public' if answer == 'yes-public' else 'community'
            if (
                not await guild_modules_service.enabled(guild.id, 'marketplace')
                or not self._can_offer_pickup(binding, row['source_kind'])
                or await self.sync.has_pickup_optout(guild.id, binding_channel, public=audience == 'public')
            ):
                raise ValueError('Marketplace pick-up is unavailable for this channel.')
            if audience == 'public' and binding.get('public_syndication_enabled') is not True:
                raise ValueError(f'Public sharing is no longer available here. {RESUBMIT_POST}')
            consent = self.ingestion.consent(interaction, audience, binding['policy_version'])
            if row['source_kind'] == 'forum':
                listing_id = await self._ingest_forum_thread(channel, consent=consent)
            else:
                message = await channel.fetch_message(message_id)
                if message.author.id != row['author_id']:
                    raise ValueError('Only the person who posted this can choose.')
                listing_id = await self._submit_message(message, consent, pickup=True)
            if not listing_id:
                raise ValueError('This attempt did not submit the post. Make sure your original post is still open.')
        except ValueError as exc:
            await safe_send(interaction, content=str(exc), ephemeral=True)
            return
        except nextcord.HTTPException as exc:
            content = (
                'That post is no longer available.'
                if isinstance(exc, (nextcord.NotFound, nextcord.Forbidden))
                else 'Discord is temporarily unavailable. Please try again.'
            )
            await safe_send(interaction, content=content, ephemeral=True)
            return
        # The submission already committed. A prompt bookkeeping failure must not report it as unsaved.
        try:
            await db.execute(
                "UPDATE marketplace_consent_prompts SET answer='yes', answered_at=now() WHERE message_id=$1", message_id
            )
            await self._delete_prompt(channel, row['prompt_message_id'])
        except DatabaseUnavailableError:
            logger.warning('Marketplace submission saved but consent prompt could not be marked answered')
        await safe_send(interaction, content=submission_queued(listing_id), ephemeral=True)

    @commands.Cog.listener()
    async def on_guild_join(self, guild):
        await self.discover(guild)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        await self.discover(channel.guild, only=channel)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, _before, after):
        await self.discover(after.guild, only=after)

    @commands.Cog.listener()
    async def on_thread_update(self, before, after):
        if (before.name, before.applied_tags, before.archived, before.locked) != (
            after.name,
            after.applied_tags,
            after.archived,
            after.locked,
        ):
            await self._ingest_forum_thread(after)

    @commands.Cog.listener()
    async def on_thread_delete(self, thread):
        await self.ingestion.source_state(f'MP{thread.id}', 'deleted')

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.guild is None or message.author.bot or message.webhook_id is not None:
            return
        # Forum starter fallback.
        if isinstance(message.channel, nextcord.Thread) and message.id == message.channel.id:
            if isinstance(message.channel.parent, nextcord.ForumChannel):
                await self._prompt(message, 'forum', message.channel.parent_id)
                await self._ingest_forum_thread(message.channel)
            return
        # Connected text channel: a post that looks like a listing gets the consent question.
        # Nothing is collected unless its author taps yes; other chat is never collected.
        if isinstance(message.channel, nextcord.TextChannel) and await self.looks_like_listing(message):
            await self._prompt(message, 'text', message.channel.id)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        source = await db.fetch_one(
            'SELECT s.*,l.source FROM marketplace_core_sources s JOIN marketplace_listings l ON l.id=s.listing_id WHERE s.message_id=$1',
            payload.message_id,
        )
        if source:
            await self._refresh_source(source)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        source = await db.fetch_one(
            'SELECT listing_id FROM marketplace_core_sources WHERE message_id=$1', payload.message_id
        )
        if source:
            await self.ingestion.source_state(source['listing_id'], 'deleted')

    @marketplace.subcommand(name='post', description='Create a listing and submit it to VEKA')
    @rate_limit('marketplace')
    @safe_slash_command(requires_db=True)
    async def mp_post(
        self,
        interaction,
        title: str,
        price: str,
        category: str,
        # Discord rejects the whole /marketplace command when a required option follows an optional one.
        currency: str = nextcord.SlashOption(description='Currency code for the price', required=True),
        own_item: bool = nextcord.SlashOption(description='I own this item', required=True),
        description: str = '',
        public: bool = False,
        image: nextcord.Attachment | None = None,
    ):
        if interaction.guild is None:
            await safe_send(interaction, content='Use this command inside a configured server.', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            if own_item is not True:
                raise ValueError('Confirm that you own this item before submitting it.')
            currency = currency.strip().upper()
            if currency not in await self.sync.currencies():
                raise ValueError('Choose a currency currently supported by VEKA (see autocomplete).')
            channel, binding = await self._destination(interaction)
            if channel is None or binding is None:
                raise ValueError('Choose a readable, writable marketplace channel with an enabled core binding.')
            listing_id = await self.ingestion.save(
                guild_id=interaction.guild.id,
                channel_id=channel.id,
                message_id=interaction.id,
                author_id=interaction.user.id,
                source_kind='command',
                title=title,
                description=description,
                price=validate_price(price),
                currency=currency,
                category_id=str(uuid.UUID(category)),
                attachments=[image] if image else [],
                consent=self.ingestion.consent(
                    interaction, 'public' if public else 'community', binding['policy_version']
                ),
            )
            await safe_send(
                interaction,
                content=submission_queued(listing_id),
                ephemeral=True,
            )
        except ValueError as exc:
            await safe_send(interaction, content=str(exc), ephemeral=True)

    async def _destination(self, interaction):
        if not interaction.guild or not isinstance(interaction.user, nextcord.Member):
            return None, None
        current = interaction.channel
        if isinstance(current, nextcord.Thread):
            current = interaction.guild.get_channel(current.parent_id)
        fallback = await guild_settings_service.resolve_channel(interaction.guild, 'marketplace_channel_id')
        for channel in (current, fallback):
            if (
                not isinstance(channel, (nextcord.TextChannel, nextcord.ForumChannel))
                or channel.guild.id != interaction.guild.id
            ):
                continue
            permissions = channel.permissions_for(interaction.user)
            if not permissions.view_channel or not permissions.send_messages:
                continue
            binding = await self.sync.binding(interaction.guild.id, channel.id)
            if binding:
                return channel, binding
        return None, None

    @mp_post.on_autocomplete('currency')
    async def currency_autocomplete(self, interaction, currency: str):
        try:
            codes = await self.sync.currencies()
        except (DatabaseUnavailableError, CoreError):
            codes = ()
        prefix = currency.strip().upper()
        await interaction.response.send_autocomplete([code for code in codes if code.startswith(prefix)][:25])

    @mp_post.on_autocomplete('category')
    async def category_autocomplete(self, interaction, category: str):
        _, binding = await self._destination(interaction)
        choices = (
            {
                c['name'][:100]: c['id']
                for c in binding['categories']
                if c['active'] and category.casefold() in c['name'].casefold()
            }
            if binding
            else {}
        )
        await interaction.response.send_autocomplete(dict(list(choices.items())[:25]))

    @marketplace.subcommand(name='submit', description='Consent to share your own Discord marketplace post on VEKA')
    @rate_limit('marketplace')
    @safe_slash_command(requires_db=True)
    async def mp_submit(
        self,
        interaction,
        own_item: bool = nextcord.SlashOption(description='I own this item', required=True),
        message_id: str | None = nextcord.SlashOption(
            description='Your message ID (not needed in a forum post)', default=None
        ),
        public: bool = nextcord.SlashOption(description=PUBLIC_OPTION, default=False),
    ):
        await interaction.response.defer(ephemeral=True)
        try:
            if own_item is not True:
                raise ValueError('Confirm that you own this item before submitting it.')
            channel = interaction.channel
            forum = isinstance(channel, nextcord.Thread) and isinstance(channel.parent, nextcord.ForumChannel)
            if not interaction.guild or not (forum or isinstance(channel, nextcord.TextChannel)):
                raise ValueError(RESUBMIT_POST)
            perms = channel.permissions_for(interaction.user)
            if not perms.view_channel or not perms.read_message_history:
                raise ValueError('You need access to the original post and its message history.')
            audience = 'public' if public else 'community'
            binding = await self.sync.binding(interaction.guild.id, channel.parent_id if forum else channel.id)
            if not binding or binding['mode'] != ('forum' if forum else 'text'):
                raise ValueError(
                    'Marketplace submissions are unavailable here. Ask a server admin to check the channel.'
                )
            if forum:
                if channel.owner_id != interaction.user.id or (
                    message_id is not None and message_id != str(channel.id)
                ):
                    raise ValueError('Run this inside your own forum post without a message ID.')
                if channel.archived or channel.locked:
                    raise ValueError('Only an open forum post can be submitted.')
                consent = self.ingestion.consent(interaction, audience, binding['policy_version'])
                # Same policy, author and opt-out checks as the consent button.
                listing_id = await self._ingest_forum_thread(channel, consent=consent)
            else:
                if not message_id or not re.fullmatch(r'[0-9]{1,19}', message_id) or not 0 < int(message_id) < 2**63:
                    raise ValueError(
                        'Copy the message ID of your own post in this channel and run `/marketplace submit` with it.'
                    )
                message = await channel.fetch_message(int(message_id))
                if message.author.id != interaction.user.id or message.author.bot or message.webhook_id:
                    raise ValueError('You can submit only your own message.')
                consent = self.ingestion.consent(interaction, audience, binding['policy_version'])
                listing_id = await self._submit_message(message, consent)
            if not listing_id:
                raise ValueError('This attempt did not submit the post. Make sure your original post is still open.')
            await safe_send(interaction, content=submission_queued(listing_id), ephemeral=True)
        except ValueError as exc:
            await safe_send(interaction, content=str(exc), ephemeral=True)
        except nextcord.HTTPException as exc:
            content = (
                'The original message is not available here. Check the message ID and channel.'
                if isinstance(exc, (nextcord.NotFound, nextcord.Forbidden))
                else 'Discord could not load the original post right now. Try again shortly.'
            )
            await safe_send(interaction, content=content, ephemeral=True)

    async def _submit_message(self, message, consent, *, pickup: bool = False):
        async with self._observation_lock:
            binding = await self.sync.binding(message.guild.id, message.channel.id)
            if (
                not binding
                or binding['mode'] != 'text'
                or not await guild_modules_service.enabled(message.guild.id, 'marketplace')
            ):
                raise ValueError('Text submissions are disabled here.')
            if pickup and (
                not self._can_offer_pickup(binding, 'text')
                or await self.sync.has_pickup_optout(
                    message.guild.id, message.channel.id, public=consent['audience'] == 'public'
                )
            ):
                raise ValueError('Marketplace pick-up is unavailable for this channel.')
            if message.author.bot or message.webhook_id:
                raise ValueError('Bot/webhook messages are not submissions.')
            # The /submit interaction is the explicit confirmation, not passive scraping.
            # Reconciliation only ever calls this for already-persisted submitted source IDs.
            title = clip_text(message.content.strip().partition('\n')[0], 100)
            if len(title) < 3 and any((a.content_type or '').startswith('image/') for a in message.attachments):
                title = 'Discord marketplace listing'
            price, currency = self._price(title, message.content)
            return await self.ingestion.save(
                guild_id=message.guild.id,
                channel_id=message.channel.id,
                message_id=message.id,
                author_id=message.author.id,
                source_kind='text',
                title=title,
                description=message.content,
                price=price,
                currency=currency,
                category_id=binding.get('default_category_id'),
                attachments=message.attachments,
                edited_at=message.edited_at,
                consent=consent,
            )

    @marketplace.subcommand(name='browse', description='Browse authorized listings in this server')
    @safe_slash_command(requires_db=True)
    async def mp_browse(self, interaction, category: str | None = None):
        try:
            rows = await self.ingestion.rows(interaction, category=category)
            await self._show_rows(interaction, rows)
        except ValueError:
            await safe_send(interaction, content='Choose a category from the current core taxonomy.', ephemeral=True)

    @marketplace.subcommand(name='view', description='Privately view a listing you may read')
    @safe_slash_command(requires_db=True)
    async def mp_view(self, interaction, listing_id: str):
        rows = await self.ingestion.rows(interaction, listing_id=listing_id)
        if not rows:
            await safe_send(interaction, content='Listing unavailable in this server.', ephemeral=True)
            return
        row = rows[0]
        embed = nextcord.Embed(title=clip_text(row['title'], 220), description=clip_text(row['description'], 3000))
        if row['core_listing_id'] and website_visible(row):
            embed.url = 'https://veka.gg/marketplace/' + str(row['core_listing_id'])
            embed.add_field(
                name='Seller and contact',
                value='Open the VEKA listing for its current seller contact options.',
                inline=False,
            )
        embed.add_field(
            name='Price', value=f'{row["price"]} {row["currency"]}' if row['price'] is not None else 'Ask seller'
        )
        label, next_step = submission_status(row)
        embed.add_field(name='Status', value=label)
        if next_step and row['discord_id'] == str(interaction.user.id):
            embed.add_field(name='Next step', value=next_step, inline=False)
        stored = await image_store.get(listing_id) if not row['image_missing'] else None
        if stored:
            embed.set_image(url='attachment://listing.webp')
        elif row['image_missing']:
            embed.add_field(
                name='Images',
                value='Open the VEKA listing for its gallery.' if embed.url else 'Images are not available here.',
                inline=False,
            )
        await safe_send(interaction, embed=embed, file=stored.file() if stored else None, ephemeral=True)

    @marketplace.subcommand(name='mylistings', description='Your submissions in this server')
    @safe_slash_command(requires_db=True)
    async def mp_mylistings(self, interaction):
        await self._show_rows(interaction, await self.ingestion.rows(interaction, mine=True), mine=True)

    @marketplace.subcommand(name='withdraw', description='Withdraw your listing through core')
    @safe_slash_command(requires_db=True)
    async def mp_withdraw(self, interaction, listing_id: str):
        await self._owner_action(interaction, listing_id, 'withdraw')

    @marketplace.subcommand(name='bump', description='Request an expiry renewal through core')
    @rate_limit('marketplace')
    @safe_slash_command(requires_db=True)
    async def mp_bump(self, interaction, listing_id: str):
        await self._owner_action(interaction, listing_id, 'renew')

    async def _owner_action(self, interaction, listing_id, action):
        try:
            if not interaction.guild:
                raise ValueError('Use this command in the listing’s server.')
            await self.ingestion.owner_action(
                listing_id, interaction.guild.id, interaction.user.id, interaction.id, action
            )
            await safe_send(
                interaction,
                content='Action queued. Core enforces ownership, lifecycle and renewal cooldown.',
                ephemeral=True,
            )
        except ValueError as exc:
            await safe_send(interaction, content=str(exc), ephemeral=True)

    @marketplace.subcommand(name='search', description='Search authorized listings in this server')
    @safe_slash_command(requires_db=True)
    async def mp_search(self, interaction, query: str):
        enhanced = self.bot.get_cog('MarketplaceEnhanced')
        if enhanced is None:
            await safe_send(interaction, content='Marketplace search is temporarily unavailable.', ephemeral=True)
            return
        await enhanced.search_slash(interaction, query)

    async def _show_rows(self, interaction, rows, *, mine: bool = False):
        if mine:
            embed = nextcord.Embed(
                title='Your marketplace listings',
                description=(
                    'Latest 10 readable submissions in this server. Use `/marketplace view` with the listing ID for details.'
                    if rows
                    else 'No submissions found in channels you can read in this server.'
                ),
            )
        else:
            embed = nextcord.Embed(title='Marketplace', description='No readable listings here.' if not rows else None)
        for row in rows[:10]:
            label = submission_status(row)[0] if mine else row['status']
            embed.add_field(
                name=clip_text(row['title'], 100),
                value=f'`{row["id"]}` · {row["price"] if row["price"] is not None else "Ask seller"} {row["currency"]} · {label}',
                inline=False,
            )
        await safe_send(interaction, embed=embed, ephemeral=True)

    @commands.command(name='marketplace_sync')
    @bot_operator_only()
    @safe_command(requires_db=True)
    async def mp_sync(self, ctx):
        await self.sync.refresh_bindings()
        await self.sync.reconcile()
        await safe_send(
            ctx,
            content='Bindings/receipts reconciled. See core admin for permanent queue conflicts; no global cross-server republication occurs.',
        )

    @commands.command(name='marketplace_queue')
    @bot_operator_only()
    @safe_command(requires_db=True)
    async def mp_queue(self, ctx):
        rows = await db.fetch(
            'SELECT status,count(*) AS count,min(created_at) AS oldest FROM marketplace_core_outbox GROUP BY status ORDER BY status'
        )
        text = '; '.join(f'{r["status"]}: {r["count"]} (oldest {r["oldest"].isoformat()})' for r in rows)
        await safe_send(ctx, content=text or 'Marketplace queue is empty.')

    @commands.command(name='marketplace_retry')
    @bot_operator_only()
    @safe_command(requires_db=True)
    async def mp_retry(self, ctx, event_id: str):
        try:
            await self.sync.retry_event(event_id, ctx.author.id)
            await safe_send(
                ctx, content='Immutable event queued for retry; policy/revision conflicts need a fresh submission.'
            )
        except ValueError as exc:
            await safe_send(ctx, content=str(exc))

    async def _deliver_event(self, event):
        if event['type'] == 'listing.changed' and not event.get('delivery'):
            return  # Only update projection; never edit a member's source post.
        delivery = event.get('delivery')
        if not delivery:
            return
        guild = self.bot.get_guild(int(delivery['guild_id']))
        channel = guild.get_channel(int(delivery['channel_id'])) if guild else None
        if not isinstance(channel, (nextcord.TextChannel, nextcord.ForumChannel)) or channel.guild.id != guild.id:
            raise CoreError(503, 'discord_destination_unavailable')
        publication = await db.fetch_one(
            'SELECT * FROM marketplace_core_publications WHERE publication_key=$1', delivery['publication_key']
        )
        if publication and (publication['guild_id'], publication['channel_id']) != (guild.id, channel.id):
            raise CoreError(409, 'publication_identity_conflict')
        version = int(event['canonical_version'])
        remove = event['type'] == 'listing.unpublish' or not event.get('listing') or event['public_state'] != 'public'
        if event.get('expires_at') and datetime.fromisoformat(
            event['expires_at'].replace('Z', '+00:00')
        ) <= datetime.now(UTC):
            remove = True
        if publication and (publication['canonical_version'] >= version or publication['removed']):
            return
        binding = await self.sync.binding(guild.id, channel.id)
        if not remove and (
            not binding
            or not binding.get('publication_enabled')
            or not binding.get('public_syndication_enabled')
            or not await guild_modules_service.enabled(guild.id, 'marketplace')
        ):
            raise CoreError(403, 'publication_disabled')
        if publication:
            target = (
                guild.get_thread(publication['thread_id']) or await guild.fetch_channel(publication['thread_id'])
                if publication['thread_id']
                else channel
            )
            try:
                message = await target.fetch_message(publication['message_id'])
                if message.author.id != self.bot.user.id:
                    raise CoreError(409, 'publication_owner_conflict')
                if remove:
                    await message.delete()
                else:
                    await message.edit(embed=self._publication_embed(event), attachments=[])
            except nextcord.NotFound:
                if not remove:
                    raise CoreError(409, 'publication_missing') from None
            await db.execute(
                'UPDATE marketplace_core_publications SET canonical_version=$2,removed=$3 WHERE publication_key=$1',
                delivery['publication_key'],
                version,
                remove,
            )
            return
        if remove:
            return
        embed = self._publication_embed(event)
        listing = event['listing']
        file = None
        if listing['images']:
            asset = str(uuid.UUID(listing['images'][0]['asset_id']))
            stored = await self.sync.client.request('GET', '/v1/integrations/marketplace/media/' + asset, binary=True)
            file = stored.file()
            embed.set_image(url='attachment://' + file.filename)
        if isinstance(channel, nextcord.ForumChannel):
            tag_ids = {
                m['tag_id'] for m in binding.get('tag_categories', []) if m['category_id'] == listing['category_id']
            }
            tags = [tag for tag in channel.available_tags if str(tag.id) in tag_ids][:1]
            if channel.flags.require_tag and not tags:
                raise CoreError(422, 'publication_tag_required')
            result = await outbound.create_thread(
                channel,
                kind='marketplace_publish',
                name=listing['title'][:100],
                embed=embed,
                file=file,
                applied_tags=tags,
                dedupe_key=delivery['publication_key'],
            )
            if not result.ok or result.thread is None:
                raise CoreError(503, 'discord_delivery_failed')
            message_id, thread_id = result.thread.id, result.thread.id
        else:
            result = await outbound.send(
                channel, kind='marketplace_publish', embed=embed, file=file, dedupe_key=delivery['publication_key']
            )
            if not result.ok or result.message is None:
                raise CoreError(503, 'discord_delivery_failed')
            message_id, thread_id = result.message.id, None
        await db.execute(
            'INSERT INTO marketplace_core_publications(publication_key,guild_id,channel_id,message_id,thread_id,listing_id,canonical_version) '
            'VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING',
            delivery['publication_key'],
            guild.id,
            channel.id,
            message_id,
            thread_id,
            uuid.UUID(event['listing_id']),
            version,
        )

    @staticmethod
    def _publication_embed(event):
        listing = event['listing']
        embed = nextcord.Embed(
            title=clip_text(listing['title'], 220),
            description=clip_text(listing['description_plaintext'], 3000),
            url='https://veka.gg/marketplace/' + str(uuid.UUID(event['listing_id'])),
        )
        price = listing['price']
        embed.add_field(
            name='Price',
            value=f'{Decimal(price["amount_minor"]) / 100} {price["currency"]}'
            if price['amount_minor'] is not None
            else 'Ask seller',
        )
        return embed


def setup(bot):
    bot.add_cog(Marketplace(bot))
