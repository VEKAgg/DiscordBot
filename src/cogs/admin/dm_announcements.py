"""DM announcements: message this server's members, a role, quiet members or people who left.

Rules, limits and storage live in ``src/services/dm_announcements.py``. This cog only does what needs
Discord: it counts who can be reached, shows the exact message for confirmation, and sends one DM at a time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import nextcord
from nextcord.ext import commands, tasks

from src.core.runtime_state import runtime_state
from src.database.database import db
from src.services import dm_announcements as service
from src.services.dm_announcements import CampaignError
from src.services.guild_modules_service import guild_modules_service
from src.services.guild_settings_service import guild_settings_service
from src.utils.embeds import error_embed, info_embed, success_embed
from src.utils.outbound import SendOutcome, SendStatus, outbound
from src.utils.safety import (
    DatabaseUnavailableError,
    bot_operator_only,
    permission_guard,
    safe_background_task,
    safe_command,
    safe_send,
    safe_slash_command,
)
from src.utils.ttlcache import TTLDict

logger = logging.getLogger('VEKA.dm_announcements')


def _is_guild_administrator(source: Any) -> bool:
    """Owner or Administrator of this server. Bot operators get no pass: this messages someone else's members."""
    user = getattr(source, 'user', None) or getattr(source, 'author', None)
    guild = getattr(source, 'guild', None)
    member = guild.get_member(user.id) if guild and user else None
    return member is not None and (guild.owner_id == member.id or member.guild_permissions.administrator)


def guild_administrator_only():
    return permission_guard(
        _is_guild_administrator, 'Only the server owner and members with Administrator can send DM announcements.'
    )


BUTTON_PREFIX = 'dmann:'  # custom_id: dmann:<action>:<guild_id>:<campaign_id, 0 on panels>
KIND = 'dm_announcement'
UNREACHABLE_CODES = {'50007', '50278'}  # closed DMs, no shared server
SKIPS_PER_TICK = 100
MEMBER_LIST_TIMEOUT = 20.0
NO_AUDIT_LOG = (
    ' VEKA needs the View Audit Log permission to tell leaving from being kicked, so it does not remember anyone '
    'who leaves until it has it.'
)

AUDIENCE_TEXT = {
    'members': 'current members',
    'role': 'members with one role',
    'inactive': 'quiet members',
    'former': 'people who left',
}
ERROR_TEXT = {
    'nobody_reachable': 'Nobody can be messaged for this audience right now.',
    'no_activity_data': 'VEKA has not recorded activity here for that long yet, so it cannot tell who is quiet.',
    'expired': 'It was not finished in time.',
    'too_many_failures': 'Several DMs in a row could not be delivered. Check the message before resuming.',
    'many_stops': 'Many people pressed Stop after this message. Think twice before resuming.',
    'discord_hold': 'Discord pushed back, so sending is on hold for the whole bot. A bot operator has to release it.',
    'module_disabled': 'DM announcements are turned off in this server.',
    'guild_unavailable': 'VEKA could not see this server.',
    'preview_failed': 'Counting the members failed. Try again.',
}


def buttons(guild_id: int, campaign_id: int, *actions: tuple[str, str, nextcord.ButtonStyle]) -> nextcord.ui.View:
    """Buttons handled by ``on_interaction``, so they keep working after restarts."""
    # The listener answers, so nextcord must neither answer first nor keep every sent view in memory.
    view = nextcord.ui.View(timeout=None, auto_defer=False, prevent_update=False)
    for action, label, style in actions:
        view.add_item(
            nextcord.ui.Button(label=label, style=style, custom_id=f'{BUTTON_PREFIX}{action}:{guild_id}:{campaign_id}')
        )
    return view


def announcement_embed(guild: nextcord.Guild, campaign: Any, *, in_channel: bool = False) -> nextcord.Embed:
    embed = nextcord.Embed(title=campaign['title'], description=campaign['body'], color=nextcord.Color.orange())
    embed.set_author(name=guild.name[:256], icon_url=guild.icon.url if guild.icon else None)
    if campaign['link_url']:
        embed.add_field(name='Link', value=campaign['link_url'], inline=False)
    if not in_channel:
        why = (
            f'You were a member of {guild.name}. This is the only message you get after leaving.'
            if campaign['audience'] == 'former'
            else f'You get this because you are a member of {guild.name}.'
        )
        embed.set_footer(text=f'{why} Press Stop to end these messages.')
    return embed


def dm_view(guild_id: int, campaign_id: int) -> nextcord.ui.View:
    return buttons(
        guild_id,
        campaign_id,
        ('stop', 'Stop messages from this server', nextcord.ButtonStyle.secondary),
        ('stopall', 'Stop from every server', nextcord.ButtonStyle.secondary),
    )


def panel_view(guild_id: int) -> nextcord.ui.View:
    return buttons(
        guild_id,
        0,
        ('start', 'Get announcements', nextcord.ButtonStyle.success),
        ('stop', 'Stop announcements', nextcord.ButtonStyle.secondary),
    )


def duration_text(count: int) -> str:
    """How long sending takes at best, given the bot-wide limits."""
    if count > service.DAILY_CAP:
        return f'about {math.ceil(count / service.DAILY_CAP)} days'
    minutes = math.ceil(count * service.MIN_INTERVAL_SECONDS / 60)
    return f'about {minutes} min' if minutes < 60 else f'about {math.ceil(minutes / 60)} h'


def progress_text(row: Any) -> str:
    lines = [
        f'**{row["title"]}** to {AUDIENCE_TEXT[row["audience"]]}',
        f'Status: {row["status"].replace("_", " ")}',
        f'Sent {row["sent"]} of {row["reachable"]}, closed DMs {row["unreachable"]}, failed {row["failed"]}, '
        f'skipped {row["skipped"]}, pressed Stop {row["stops"]}',
    ]
    if row['error']:
        lines.append(ERROR_TEXT.get(row['error'], row['error']))
    return '\n'.join(lines)


async def write_audit(conn, guild_id: int, actor_id: int, action: str, details: dict[str, Any]) -> None:
    await conn.execute(
        """INSERT INTO audit_logs (user_id, action, details, guild_id, severity)
           VALUES ($1, $2, $3::jsonb, $4, 'info')""",
        str(actor_id),
        action,
        json.dumps({'source': 'discord', **details}),
        str(guild_id),
    )


class ComposeModal(nextcord.ui.Modal):
    def __init__(self, cog: DMAnnouncements, options: dict[str, Any]) -> None:
        super().__init__(title='Write the announcement', timeout=900)
        self.cog = cog
        self.options = options
        self.headline: nextcord.ui.TextInput = nextcord.ui.TextInput(label='Title', max_length=200)
        self.message: nextcord.ui.TextInput = nextcord.ui.TextInput(
            label='Message', style=nextcord.TextInputStyle.paragraph, max_length=2000
        )
        self.link: nextcord.ui.TextInput = nextcord.ui.TextInput(
            label='Link (optional)', placeholder='https://', max_length=500, required=False
        )
        for item in (self.headline, self.message, self.link):
            self.add_item(item)

    async def callback(self, interaction: nextcord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.cog.start(
            interaction,
            title=self.headline.value or '',
            body=self.message.value or '',
            link_url=self.link.value,
            **self.options,
        )


class ConfirmView(nextcord.ui.View):
    def __init__(self, cog: DMAnnouncements, campaign: Any, runner_id: int) -> None:
        super().__init__(timeout=840)  # the preview itself expires after 15 minutes
        self.cog = cog
        self.campaign = campaign
        self.runner_id = runner_id
        self.children[0].label = f'Send to {campaign["reachable"]}'  # type: ignore[attr-defined]

    async def interaction_check(self, interaction: nextcord.Interaction) -> bool:
        # Checked again here: the author may have lost the role since writing it.
        if interaction.user and interaction.user.id == self.runner_id and _is_guild_administrator(interaction):
            return True
        await interaction.response.send_message(
            'Only the administrator who wrote this can use these buttons.', ephemeral=True
        )
        return False

    async def _apply(self, interaction: nextcord.Interaction, action: str, done: str) -> None:
        guild_id, campaign_id = self.campaign['guild_id'], self.campaign['id']
        try:
            async with db.transaction() as conn:
                if action == 'confirmed':
                    await service.confirm_campaign(
                        conn, guild_id, campaign_id, self.runner_id, self.campaign['reachable']
                    )
                else:
                    await service.cancel_campaign(conn, guild_id, campaign_id)
                await write_audit(
                    conn, guild_id, self.runner_id, f'dm_announcement_{action}', {'campaign_id': campaign_id}
                )
            text = done
        except CampaignError as exc:
            text = exc.message
        except Exception as exc:
            logger.warning('Announcement %s could not be %s: %s', campaign_id, action, type(exc).__name__)
            text = 'That did not work. Check `/dmannounce status` and try again.'
        self.stop()
        await interaction.response.edit_message(content=text, view=None)

    @nextcord.ui.button(label='Send', style=nextcord.ButtonStyle.danger)
    async def send_button(self, _button: nextcord.ui.Button, interaction: nextcord.Interaction) -> None:
        await self._apply(interaction, 'confirmed', 'Sending has started. Follow it with `/dmannounce status`.')

    @nextcord.ui.button(label='Cancel', style=nextcord.ButtonStyle.secondary)
    async def cancel_button(self, _button: nextcord.ui.Button, interaction: nextcord.Interaction) -> None:
        await self._apply(interaction, 'cancelled', 'Cancelled. Nothing was sent.')


class DMAnnouncements(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._stalled: TTLDict[int, bool] = TTLDict(ttl=600, maxsize=5000)  # servers not worth waiting for now
        self._next_dm_at = 0.0  # monotonic; counts from the end of the last send, which can be slow

    async def cog_ready(self) -> None:
        if not self.dispatch.is_running():
            self.dispatch.start()
        if not self.reconcile.is_running():
            self.reconcile.start()

    def cog_unload(self) -> None:
        self.dispatch.cancel()
        self.reconcile.cancel()

    # ------------------------------------------------------------------ who can be reached

    def _is_current(self, guild: nextcord.Guild) -> bool:
        """Whether this is the live server object with its full member list. Otherwise absence proves nothing."""
        return self.bot.get_guild(guild.id) is guild and not guild.unavailable and bool(guild.chunked)

    async def _members_loaded(self, guild: nextcord.Guild) -> bool:
        """Load the member list if needed. Discord may never finish it, so the wait is bounded."""
        if self._is_current(guild):
            return True
        if guild.unavailable or guild.id in self._stalled:
            return False
        try:
            await asyncio.wait_for(guild.chunk(), timeout=MEMBER_LIST_TIMEOUT)
        except TimeoutError:
            logger.warning('Member list of guild %s did not load in time', guild.id)
        if self._is_current(guild):
            return True
        self._stalled.set(guild.id, True)
        return False

    def _shares_server(self, user_id: int) -> bool:
        return any(guild.get_member(user_id) is not None for guild in self.bot.guilds)

    def _target(self, guild: nextcord.Guild, campaign: Any, user_id: int) -> tuple[Any, str | None]:
        """The person to message now, or the reason they no longer belong to the audience."""
        member = guild.get_member(user_id)
        if campaign['audience'] == 'former':
            if member is not None:
                return None, 'rejoined'
            user = self.bot.get_user(user_id)
            return (user, None) if user is not None and self._shares_server(user_id) else (None, 'no_shared_server')
        if member is None:
            return None, 'left_server'
        if member.bot or member.pending:
            return None, 'not_eligible'
        if campaign['audience'] == 'role' and all(role.id != campaign['role_id'] for role in member.roles):
            return None, 'role_removed'
        return member, None

    async def _candidates(self, guild: nextcord.Guild, campaign: Any) -> list[int]:
        if campaign['audience'] == 'former':
            return await service.former_candidates(guild.id)
        members = [m for m in guild.members if not m.bot and not m.pending]
        if campaign['audience'] == 'role':
            members = [m for m in members if any(role.id == campaign['role_id'] for role in m.roles)]
        elif campaign['audience'] == 'inactive':
            days = campaign['inactive_days']
            active = await service.recently_active(guild.id, days, [m.id for m in members])
            joined_before = datetime.now(UTC) - timedelta(days=days)
            members = [m for m in members if m.id not in active and m.joined_at and m.joined_at < joined_before]
        return [m.id for m in members]

    async def build_preview(self, campaign_id: int) -> Any:
        """Count and freeze the audience of a requested campaign. Returns its row, or None if not ours."""
        campaign = await service.claim_preview(campaign_id)
        if campaign is None:
            return None
        guild = self.bot.get_guild(campaign['guild_id'])
        if guild is None:
            await service.fail_preview(campaign, 'guild_unavailable')
            return None
        try:
            if campaign['audience'] == 'inactive' and not (
                await guild_modules_service.enabled(guild.id, 'activity')
                and await service.has_activity_history(guild.id, campaign['inactive_days'])
            ):
                await service.fail_preview(campaign, 'no_activity_data')
                return await service.get_campaign(guild.id, campaign_id)
            if not await self._members_loaded(guild):
                await service.fail_preview(campaign, 'preview_failed')
                return await service.get_campaign(guild.id, campaign_id)
            candidates = await self._candidates(guild, campaign)
            reachable = [
                user_id
                for user_id in await service.without_refusals(guild.id, candidates)
                if self._target(guild, campaign, user_id)[1] is None
            ]
            return await service.store_preview(campaign, len(candidates), reachable)
        except Exception:
            logger.warning('Preview of announcement %s failed', campaign_id, exc_info=True)
            await service.fail_preview(campaign, 'preview_failed')
            return await service.get_campaign(guild.id, campaign_id)

    async def handle_campaign(self, campaign_id: int) -> None:
        """NOTIFY from the dashboard API: count the audience of a new request."""
        await self.build_preview(campaign_id)

    async def process_requests(self) -> None:
        for campaign_id in await service.pending_previews():
            await self.build_preview(campaign_id)

    # ------------------------------------------------------------------ sending

    @tasks.loop(minutes=1)
    @safe_background_task(name='dm_announcement_reconcile')
    async def reconcile(self) -> None:
        if not runtime_state.db_available:
            return
        await service.recover_interrupted()
        for campaign in await service.finish_campaigns():
            await self._report(campaign)
        await self.process_requests()

    @tasks.loop(seconds=5)
    @safe_background_task(name='dm_announcement_dispatch')
    async def dispatch(self) -> None:
        """Send at most one DM. The database enforces the pace and the daily limit."""
        if time.monotonic() < self._next_dm_at or not runtime_state.db_available:
            return
        if outbound.snapshot()['dm_breaker_open']:
            return  # several undeliverable DMs in a row, from any feature: wait out the cool-off
        for campaign in await service.next_campaigns():
            try:
                if await self._advance(campaign):
                    return
            except DatabaseUnavailableError:
                raise
            except Exception:  # one server's problem must not stop the others
                logger.warning('Announcement %s could not continue', campaign['id'], exc_info=True)

    @reconcile.before_loop
    @dispatch.before_loop
    async def _before_loops(self) -> None:
        await self.bot.wait_until_ready()

    async def _advance(self, campaign: Any) -> bool:
        """Move one campaign on. True if a DM was attempted."""
        enabled = await guild_modules_service.enabled(campaign['guild_id'], service.MODULE)
        if enabled is None:
            return False  # unknown: wait
        if not enabled:
            await service.pause_with_error(campaign['id'], 'module_disabled')
            return False
        if campaign['audience'] == 'inactive' and not await guild_modules_service.enabled(
            campaign['guild_id'], 'activity'
        ):
            await service.pause_with_error(campaign['id'], 'no_activity_data')
            return False
        guild = self.bot.get_guild(campaign['guild_id'])
        if guild is None or not await self._members_loaded(guild):
            return False
        await self._post_in_channel(guild, campaign)
        for _ in range(SKIPS_PER_TICK):
            user_id = await service.peek_recipient(campaign['id'])
            if user_id is None:
                return False
            user, reason = self._target(guild, campaign, user_id)
            if reason:
                await service.skip_recipient(campaign['id'], user_id, reason)
                continue
            claim = await service.claim_recipient(campaign['id'], user_id)
            if claim is None:
                return False
            # The claim waited on the database: check once more that they still belong to the audience.
            if not self._is_current(guild):
                await service.return_claim(claim)
                return False
            user, reason = self._target(guild, campaign, user_id)
            if reason:
                await service.finish_recipient(claim, 'skipped', reason)
                return True
            try:
                await self._send(guild, claim, user)
            finally:
                self._next_dm_at = time.monotonic() + service.MIN_INTERVAL_SECONDS
            return True
        return False

    async def _send(self, guild: nextcord.Guild, claim: service.Claim, user: Any) -> None:
        campaign = claim.campaign
        outcome: SendOutcome = await outbound.dm(
            user,
            kind=KIND,
            embed=announcement_embed(guild, campaign),
            view=dm_view(guild.id, campaign['id']),
            dedupe_key=f'dm_announcement:{campaign["id"]}',
        )
        if outcome.ok:
            await service.finish_recipient(claim, 'sent')
            return
        if outcome.status in (SendStatus.DROPPED_BUDGET, SendStatus.BREAKER_OPEN):
            await service.return_claim(claim)  # certain that nothing was sent
            return
        if outcome.status is SendStatus.NO_SHARED_GUILD:
            await service.finish_recipient(claim, 'skipped', 'no_shared_server')
            return
        if outcome.status is SendStatus.DEDUPED:
            await service.finish_recipient(claim, 'skipped', 'duplicate')
            return
        http_status, _, code = (outcome.error or '').rpartition('/')
        if code in UNREACHABLE_CODES:
            await service.finish_recipient(
                claim, 'unreachable', 'dms_closed' if code == '50007' else 'no_shared_server'
            )
            return
        refused = outcome.status is SendStatus.FORBIDDEN or http_status in ('403', '429') or code in ('40003', '429')
        if not refused:
            await service.finish_recipient(claim, 'failed', 'delivery_unknown')
            return
        await service.finish_recipient(claim, 'failed', 'discord_refused', hold='discord_refused')
        logger.warning('Discord refused an announcement DM (%s); all campaigns are on hold', code)
        notifier = getattr(self.bot, 'notifier', None)
        if notifier is not None:
            await notifier.send_alert(
                'DM announcements on hold',
                f'Discord refused a DM (code {code}), so every campaign is paused. Check the bot in the Developer '
                'Portal first, then run `/dmannounce release`.',
                severity='ERROR',
            )

    async def _post_in_channel(self, guild: nextcord.Guild, campaign: Any) -> None:
        if campaign['post_channel_id'] is None or campaign['post_claimed_at'] is not None:
            return
        channel = guild.get_channel(campaign['post_channel_id'])
        if not isinstance(channel, nextcord.TextChannel) or not await service.claim_channel_post(campaign):
            return
        outcome = await outbound.send(
            channel,
            kind=KIND,
            embed=announcement_embed(guild, campaign, in_channel=True),
            view=panel_view(guild.id),
            dedupe_key=f'dm_announcement:{campaign["id"]}',
            essential=True,
        )
        if outcome.ok:
            await service.record_channel_post(campaign['id'])

    async def _report(self, campaign: Any) -> None:
        guild = self.bot.get_guild(campaign['guild_id'])
        if guild is None:
            return
        channel = await guild_settings_service.resolve_channel(guild, 'log_channel_id')
        if isinstance(channel, nextcord.TextChannel):
            embed = await info_embed('DM announcement finished', progress_text(campaign), contributor_source=__name__)
            await outbound.send(channel, kind='dm_announcement_report', embed=embed)

    # ------------------------------------------------------------------ member choices

    @staticmethod
    def _sees_kicks(guild: nextcord.Guild) -> bool:
        """Without View Audit Log a kick looks like leaving, so nobody is remembered."""
        return guild.me is not None and guild.me.guild_permissions.view_audit_log

    @commands.Cog.listener()
    async def on_member_remove(self, member: nextcord.Member) -> None:
        if member.bot or member.pending or not runtime_state.db_available or not self._sees_kicks(member.guild):
            return
        if await guild_modules_service.enabled(member.guild.id, service.MODULE):
            await service.member_left(member.guild.id, member.id, member.joined_at)

    @commands.Cog.listener()
    async def on_guild_audit_log_entry_create(self, entry: nextcord.AuditLogEntry) -> None:
        # ``entry.target`` is None here: nextcord looks for the member, who is already gone.
        user_id = entry._target_id
        if entry.action is nextcord.AuditLogAction.kick and user_id is not None:
            await self._removed(entry.guild, user_id)

    async def _removed(self, guild: nextcord.Guild, user_id: int) -> None:
        if runtime_state.db_available:
            # Store a new row only where a leave would be stored too.
            remember = self._sees_kicks(guild) and await guild_modules_service.enabled(guild.id, service.MODULE) is True
            await service.member_removed(guild.id, user_id, remember=remember)

    @commands.Cog.listener()
    async def on_member_join(self, member: nextcord.Member) -> None:
        if not member.bot and runtime_state.db_available:
            await service.member_joined(member.guild.id, member.id)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: nextcord.Guild, user: nextcord.User | nextcord.Member) -> None:
        await self._removed(guild, user.id)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: nextcord.Interaction) -> None:
        custom_id = str(dict(interaction.data or {}).get('custom_id', ''))
        if not custom_id.startswith(BUTTON_PREFIX) or interaction.user is None:
            return
        try:
            action, guild_raw, campaign_raw = custom_id[len(BUTTON_PREFIX) :].split(':')
            guild_id, campaign_id = int(guild_raw), int(campaign_raw)
        except ValueError:
            return
        await interaction.response.defer(ephemeral=True)
        try:
            text = await self.apply_choice(interaction.user.id, guild_id, action, campaign_id)
        except Exception as exc:
            logger.warning('Announcement choice failed: %s', type(exc).__name__)
            text = 'That could not be saved. Please try again in a minute.'
        await interaction.followup.send(text, ephemeral=True)

    async def apply_choice(self, user_id: int, guild_id: int, action: str, campaign_id: int = 0) -> str:
        """Save a member's choice from a button or command and say what it means."""
        guild = self.bot.get_guild(guild_id)
        name = guild.name if guild else 'that server'
        async with db.transaction() as conn:
            if action == 'start':
                await service.set_stopped(conn, user_id, guild_id, False)
                return f'You will get announcements from {name} by DM. You can stop at any time.'
            if action not in ('stop', 'stopall'):
                return 'This button is no longer in use.'
            await service.set_stopped(conn, user_id, service.EVERYWHERE if action == 'stopall' else guild_id, True)
            if campaign_id:
                await service.record_stop_after(conn, campaign_id, user_id)
        if action == 'stopall':
            return 'Done. No server will send you announcements through VEKA.'
        return f'Done. {name} will not send you announcements through VEKA any more.'

    # ------------------------------------------------------------------ shared command bodies

    async def start(self, source: commands.Context | nextcord.Interaction, **fields: Any) -> None:
        """Create the campaign, count the audience, and show the exact message with a Send button."""
        guild, runner = source.guild, source.author if isinstance(source, commands.Context) else source.user
        if guild is None or runner is None:
            return
        try:
            async with db.transaction() as conn:
                created = await service.create_campaign(
                    conn, guild_id=guild.id, actor_id=runner.id, source='discord', **fields
                )
                await write_audit(
                    conn,
                    guild.id,
                    runner.id,
                    'dm_announcement_created',
                    {'campaign_id': created['id'], 'audience': created['audience']},
                )
        except CampaignError as exc:
            await self._refuse(source, exc.message)
            return
        campaign = await self.build_preview(created['id'])
        if campaign is None or campaign['status'] != 'awaiting_confirmation':
            error = campaign['error'] if campaign else 'preview_failed'
            text = ERROR_TEXT.get(error, ERROR_TEXT['preview_failed'])
            if error == 'nobody_reachable' and campaign['audience'] == 'former':
                text += (
                    f' This reaches people who left in the last {service.FORMER_WINDOW.days} days and still share '
                    'another server with VEKA. Discord blocks bot DMs to everyone else who left (error 50278), so '
                    'share an invite link where they follow you.'
                )
                if not self._sees_kicks(guild):
                    text += NO_AUDIT_LOG
            await self._refuse(source, text)
            return
        count = campaign['reachable']
        text = (
            f'This goes to **{count}** of {campaign["matched"]} {AUDIENCE_TEXT[campaign["audience"]]} and takes '
            f'{duration_text(count)}. The others stopped these messages, have closed DMs or got one in the last day.\n'
            'If many people report it as spam, Discord can restrict VEKA in every server. Send only what members '
            'will want to read.'
        )
        payload: dict[str, Any] = {
            'content': text,
            'embed': announcement_embed(guild, campaign),
            'view': ConfirmView(self, campaign, runner.id),
        }
        if isinstance(source, commands.Context):
            await source.send(**payload)
        else:
            await source.followup.send(**payload, ephemeral=True)

    async def _refuse(self, source: commands.Context | nextcord.Interaction, text: str) -> None:
        embed = await error_embed('Not sent', text, contributor_source=__name__)
        await safe_send(source, embed=embed, ephemeral=True)

    async def _change(
        self, source: commands.Context | nextcord.Interaction, change: Callable[..., Awaitable[Any]], done: str
    ) -> None:
        guild, runner = source.guild, source.author if isinstance(source, commands.Context) else source.user
        campaign = await service.active_campaign(guild.id)
        if campaign is None:
            await self._refuse(source, 'There is no announcement in progress.')
            return
        try:
            async with db.transaction() as conn:
                await change(conn, guild.id, campaign['id'])
                await write_audit(
                    conn, guild.id, runner.id, f'dm_announcement_{done.lower()}', {'campaign_id': campaign['id']}
                )
        except CampaignError as exc:
            await self._refuse(source, exc.message)
            return
        embed = await success_embed(done, campaign['title'], contributor_source=__name__)
        await safe_send(source, embed=embed, ephemeral=True)

    async def _status(self, source: commands.Context | nextcord.Interaction) -> None:
        summary = await service.summary(source.guild.id)
        campaign = await service.active_campaign(source.guild.id)
        lines = [progress_text(campaign) if campaign else 'No announcement in progress.', '']
        lines.append(
            f'{summary["stopped"]} members stopped, {summary["former"]} people who left have not had their one message.'
        )
        if summary['next_allowed_at']:
            next_at = int(datetime.fromisoformat(summary['next_allowed_at']).timestamp())
            lines.append(f'Next announcement possible <t:{next_at}:R>.')
        if summary['hold']:
            lines.append(ERROR_TEXT['discord_hold'])
        embed = await info_embed('DM announcements', '\n'.join(lines), contributor_source=__name__)
        await safe_send(source, embed=embed, ephemeral=True)

    async def _history(self, source: commands.Context | nextcord.Interaction) -> None:
        rows = await service.list_campaigns(source.guild.id, limit=5)
        text = '\n\n'.join(progress_text(row) for row in rows) or 'Nothing has been sent yet.'
        embed = await info_embed('Recent DM announcements', text[:4000], contributor_source=__name__)
        await safe_send(source, embed=embed, ephemeral=True)

    async def _left_list(self, interaction: nextcord.Interaction) -> None:
        """A short private list of people the bot itself cannot message."""
        guild = interaction.guild
        if guild is None or interaction.user is None:
            return
        if not await self._members_loaded(guild):
            await self._refuse(interaction, 'The member list is still loading. Try again in a few minutes.')
            return
        remaining = await service.left_list_remaining(guild.id)
        if not remaining:
            await self._refuse(
                interaction, f'You can see {service.LEFT_LIST_PER_DAY} people a day. Try again tomorrow.'
            )
            return
        candidates = await service.former_candidates(guild.id)
        people = [user_id for user_id in candidates if not self._shares_server(user_id)][:remaining]
        names = {}
        for user_id in people:
            try:
                names[user_id] = nextcord.utils.escape_markdown(str(await self.bot.fetch_user(user_id)))
            except nextcord.HTTPException:
                names[user_id] = 'Unknown user'

        def still_allowed() -> bool:
            return self._is_current(guild) and _is_guild_administrator(interaction)

        # Loading names took a while: check everything again.
        people = [user_id for user_id in people if not self._shares_server(user_id)]
        try:
            async with db.transaction() as conn:
                rows = await service.take_left_list(conn, guild.id, interaction.user.id, people, still_allowed)
        except CampaignError as exc:
            await self._refuse(interaction, exc.message)
            return
        if not rows:
            text = (
                'Nobody new to show. People who stopped, were kicked or banned, or were shown before are left out, and '
                'someone who just left appears after about 10 minutes.'
            )
            if not self._sees_kicks(guild):
                text += NO_AUDIT_LOG
            if len(candidates) > len(people):
                text += ' The bot can message some people itself with `/dmannounce former`.'
            await self._refuse(interaction, text)
            return
        lines = [
            f'[{names[row["user_id"]]}](https://discord.com/users/{row["user_id"]}) `{row["user_id"]}` '
            f'left <t:{int(row["left_at"].timestamp())}:R>'
            for row in rows
        ]
        embed = await info_embed(
            'People who left',
            '\n'.join(lines)
            + '\n\nWrite to them yourself, one at a time, and mention something you remember about them. Sending the '
            'same message to many people is spam to Discord and can cost you your account, and so can any script. '
            'If someone does not answer, leave it there.\nEach person is shown only once.',
            contributor_source=__name__,
        )
        if not still_allowed():  # nothing may be shown to someone who just lost the role
            await self._refuse(interaction, 'Something changed in the server meanwhile. Try again.')
            return
        await safe_send(interaction, embed=embed, ephemeral=True)

    async def _panel(self, source: commands.Context | nextcord.Interaction, channel: Any) -> None:
        embed = await info_embed(
            f'Announcements from {source.guild.name}',
            'This server can send members its announcements by DM. You are included unless you stop.\n\n'
            'An announcement can go to everyone, to one role, or to members who have been quiet for a while. If you '
            f'leave, you can get one message within {service.FORMER_WINDOW.days} days, from the bot or an administrator, '
            'unless you stopped.',
            contributor_source=__name__,
        )
        outcome = await outbound.send(
            channel, kind='dm_announcement_panel', embed=embed, view=panel_view(source.guild.id), essential=True
        )
        if outcome.ok:
            done = await success_embed('Panel posted', f'Members can choose in {channel.mention}.')
            await safe_send(source, embed=done, ephemeral=True)
        else:
            await self._refuse(source, f'VEKA could not post in {channel.mention}. Check its permissions there.')

    async def _my_status(self, source: commands.Context | nextcord.Interaction) -> None:
        user = source.author if isinstance(source, commands.Context) else source.user
        stopped = await service.is_stopped(user.id, source.guild.id)
        text = (
            f'You {"do not get" if stopped else "get"} announcements from {source.guild.name}. '
            f'Use `/dms {"start" if stopped else "stop"}` to change that.'
        )
        await safe_send(source, embed=await info_embed('Your DMs', text, contributor_source=__name__), ephemeral=True)

    # ------------------------------------------------------------------ slash commands: administrators

    @nextcord.slash_command(
        name='dmannounce',
        description='Send an announcement to members by DM',
        contexts=[nextcord.InteractionContextType.guild],
        default_member_permissions=nextcord.Permissions(administrator=True),
    )
    async def announce(self, interaction: nextcord.Interaction) -> None:
        pass

    async def _compose(self, interaction: nextcord.Interaction, post_in: Any = None, **options: Any) -> None:
        options['post_channel_id'] = post_in.id if post_in else None
        await interaction.response.send_modal(ComposeModal(self, options))

    @announce.subcommand(name='members', description='Message every current member who has not stopped')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_members(
        self,
        interaction: nextcord.Interaction,
        post_in: nextcord.TextChannel = nextcord.SlashOption(
            description='Also post it in this channel', required=False, default=None
        ),
    ) -> None:
        await self._compose(interaction, post_in, audience='members')

    @announce.subcommand(name='role', description='Message members with one role')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_role(
        self,
        interaction: nextcord.Interaction,
        role: nextcord.Role = nextcord.SlashOption(description='Who gets it'),
        post_in: nextcord.TextChannel = nextcord.SlashOption(
            description='Also post it in this channel', required=False, default=None
        ),
    ) -> None:
        await self._compose(interaction, post_in, audience='role', role_id=role.id)

    @announce.subcommand(name='inactive', description='Message members who have been quiet for a while')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_inactive(
        self,
        interaction: nextcord.Interaction,
        days: int = nextcord.SlashOption(description='No activity for this many days', min_value=7, max_value=365),
    ) -> None:
        await self._compose(interaction, audience='inactive', inactive_days=days)

    @announce.subcommand(name='former', description='Invite back people who left and still share a server with VEKA')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_former(self, interaction: nextcord.Interaction) -> None:
        await self._compose(interaction, audience='former')

    @announce.subcommand(name='panel', description='Post buttons where members choose what they get')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_panel(
        self,
        interaction: nextcord.Interaction,
        channel: nextcord.TextChannel = nextcord.SlashOption(description='Where to post it'),
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        await self._panel(interaction, channel)

    @announce.subcommand(name='status', description='Show progress and when you can send again')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_status(self, interaction: nextcord.Interaction) -> None:
        await self._status(interaction)

    @announce.subcommand(name='history', description='Show the last announcements')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_history(self, interaction: nextcord.Interaction) -> None:
        await self._history(interaction)

    # No prefix version: the answer names people, and only a slash command can answer privately.
    @announce.subcommand(name='left', description='Privately show a few people who left, to write to them yourself')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_left(self, interaction: nextcord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await self._left_list(interaction)

    @announce.subcommand(name='pause', description='Pause the announcement in progress')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_pause(self, interaction: nextcord.Interaction) -> None:
        await self._change(interaction, service.pause_campaign, 'Paused')

    @announce.subcommand(name='resume', description='Resume a paused announcement')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_resume(self, interaction: nextcord.Interaction) -> None:
        await self._change(interaction, service.resume_campaign, 'Resumed')

    @announce.subcommand(name='cancel', description='Cancel the announcement in progress')
    @guild_administrator_only()
    @safe_slash_command(requires_db=True)
    async def announce_cancel(self, interaction: nextcord.Interaction) -> None:
        await self._change(interaction, service.cancel_campaign, 'Cancelled')

    @announce.subcommand(name='release', description='Bot operators: lift the hold after Discord pushed back')
    @bot_operator_only()
    @safe_slash_command(requires_db=True)
    async def announce_release(self, interaction: nextcord.Interaction) -> None:
        await self._release(interaction)

    async def _release(self, source: commands.Context | nextcord.Interaction) -> None:
        reason = await service.release_hold()
        text = 'The hold is lifted. Each server resumes its own announcement.' if reason else 'There was no hold.'
        await safe_send(source, embed=await success_embed('Hold', text, contributor_source=__name__), ephemeral=True)

    # ------------------------------------------------------------------ slash commands: members

    @nextcord.slash_command(
        name='dms',
        description='Choose whether this server may message you',
        contexts=[nextcord.InteractionContextType.guild],
    )
    async def dms(self, interaction: nextcord.Interaction) -> None:
        pass

    @dms.subcommand(name='stop', description='Stop announcements by DM')
    @safe_slash_command(requires_db=True)
    async def dms_stop(
        self,
        interaction: nextcord.Interaction,
        everywhere: bool = nextcord.SlashOption(
            description='Stop them from every server', required=False, default=False
        ),
    ) -> None:
        text = await self.apply_choice(interaction.user.id, interaction.guild.id, 'stopall' if everywhere else 'stop')
        await safe_send(interaction, content=text, ephemeral=True)

    @dms.subcommand(name='start', description='Get this server’s announcements by DM')
    @safe_slash_command(requires_db=True)
    async def dms_start(self, interaction: nextcord.Interaction) -> None:
        text = await self.apply_choice(interaction.user.id, interaction.guild.id, 'start')
        await safe_send(interaction, content=text, ephemeral=True)

    @dms.subcommand(name='status', description='Show your current choice')
    @safe_slash_command(requires_db=True)
    async def dms_status(self, interaction: nextcord.Interaction) -> None:
        await self._my_status(interaction)

    # ------------------------------------------------------------------ prefix commands

    @commands.group(name='dmannounce', invoke_without_command=True)
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command()
    async def announce_prefix(self, ctx: commands.Context) -> None:
        """Send an announcement to members by DM (administrators)"""
        text = (
            '`!dmannounce members Title | Message`\n`!dmannounce role @role Title | Message`\n'
            '`!dmannounce inactive 30 Title | Message`\n`!dmannounce former Title | Message`\n'
            '`!dmannounce panel #channel`\n`!dmannounce status`, `history`, `pause`, `resume`, `cancel`'
        )
        await safe_send(ctx, embed=await info_embed('DM announcements', text, contributor_source=__name__))

    async def _start_prefix(self, ctx: commands.Context, text: str, **options: Any) -> None:
        title, _, body = text.partition('|')
        await self.start(ctx, title=title, body=body, **options)

    @announce_prefix.command(name='members')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def members_prefix(self, ctx: commands.Context, *, text: str) -> None:
        await self._start_prefix(ctx, text, audience='members')

    @announce_prefix.command(name='role')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def role_prefix(self, ctx: commands.Context, role: nextcord.Role, *, text: str) -> None:
        await self._start_prefix(ctx, text, audience='role', role_id=role.id)

    @announce_prefix.command(name='inactive')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def inactive_prefix(self, ctx: commands.Context, days: int, *, text: str) -> None:
        await self._start_prefix(ctx, text, audience='inactive', inactive_days=days)

    @announce_prefix.command(name='former')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def former_prefix(self, ctx: commands.Context, *, text: str) -> None:
        await self._start_prefix(ctx, text, audience='former')

    @announce_prefix.command(name='panel')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def panel_prefix(self, ctx: commands.Context, channel: nextcord.TextChannel) -> None:
        await self._panel(ctx, channel)

    @announce_prefix.command(name='status')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def status_prefix(self, ctx: commands.Context) -> None:
        await self._status(ctx)

    @announce_prefix.command(name='history')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def history_prefix(self, ctx: commands.Context) -> None:
        await self._history(ctx)

    @announce_prefix.command(name='pause')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def pause_prefix(self, ctx: commands.Context) -> None:
        await self._change(ctx, service.pause_campaign, 'Paused')

    @announce_prefix.command(name='resume')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def resume_prefix(self, ctx: commands.Context) -> None:
        await self._change(ctx, service.resume_campaign, 'Resumed')

    @announce_prefix.command(name='cancel')
    @commands.guild_only()
    @guild_administrator_only()
    @safe_command(requires_db=True)
    async def cancel_prefix(self, ctx: commands.Context) -> None:
        await self._change(ctx, service.cancel_campaign, 'Cancelled')

    @announce_prefix.command(name='release')
    @bot_operator_only()
    @safe_command(requires_db=True)
    async def release_prefix(self, ctx: commands.Context) -> None:
        await self._release(ctx)

    @commands.group(name='dms', invoke_without_command=True)
    @commands.guild_only()
    @safe_command(requires_db=True)
    async def dms_prefix(self, ctx: commands.Context) -> None:
        """See or change whether this server may message you"""
        await self._my_status(ctx)

    @dms_prefix.command(name='stop')
    @commands.guild_only()
    @safe_command(requires_db=True)
    async def dms_stop_prefix(self, ctx: commands.Context, scope: str = '') -> None:
        everywhere = scope.lower() in ('everywhere', 'all')
        await safe_send(ctx, await self.apply_choice(ctx.author.id, ctx.guild.id, 'stopall' if everywhere else 'stop'))

    @dms_prefix.command(name='start')
    @commands.guild_only()
    @safe_command(requires_db=True)
    async def dms_start_prefix(self, ctx: commands.Context) -> None:
        await safe_send(ctx, await self.apply_choice(ctx.author.id, ctx.guild.id, 'start'))


def setup(bot: commands.Bot) -> None:
    bot.add_cog(DMAnnouncements(bot))
    logger.info('Loaded cog: src.cogs.admin.dm_announcements')
