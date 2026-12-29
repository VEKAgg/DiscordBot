"""Tell a server's admins, once, which features run by default and how to turn them off.

VEKA features are on by default (owner decision 2026-12-13). In exchange the people in
charge of a server are told what is running: one message per notice key, sent to the
staff channel, else the log or alert channel, else Discord's community updates channel,
else the owner by DM, else the system channel. The notice links the dashboard, and a
"Turn off" button switches a module off for members with Manage Server.
"""

from __future__ import annotations

import json
import logging
import os

import nextcord

from src.database.database import db
from src.services.guild_settings_service import guild_settings_service
from src.utils.outbound import outbound

logger = logging.getLogger('VEKA.notices')

SITE_URL = os.getenv('VEKA_SITE_URL', 'https://veka.gg').rstrip('/')
DM_ANNOUNCEMENTS_NOTICE = 'dm_announcements_v1'
DEFAULTS_NOTICE = 'defaults_v1'  # the first-run message listing everything on by default
OFF_PREFIX = 'veka:off:'  # custom_id: veka:off:<module id or setting column>:<guild_id>
# Settings a notice may switch off, with their labels. Everything else must be a module ID.
OFF_SETTINGS = {
    'presence_tracking_enabled': 'Activity tracking',
    'bump_reminder_enabled': 'Daily bump reminder',
}


def dashboard_url(guild_id: int, page: str = '') -> str:
    return f'{SITE_URL}/dashboard/{guild_id}' + (f'/{page}' if page else '')


async def already_sent(guild_id: int, notice: str) -> bool:
    return bool(
        await db.fetchval('SELECT 1 FROM guild_feature_notices WHERE guild_id = $1 AND notice = $2', guild_id, notice)
    )


def _can_post(channel, guild: nextcord.Guild) -> bool:
    me = guild.me
    if channel is None or me is None or not isinstance(channel, nextcord.TextChannel):
        return False
    perms = channel.permissions_for(me)
    return perms.view_channel and perms.send_messages and perms.embed_links


async def _destinations(guild: nextcord.Guild):
    """Admin-facing places first; a public channel only as the last resort."""
    for key in ('staff_channel_id', 'log_channel_id', 'alert_channel_id'):
        try:
            channel = await guild_settings_service.resolve_channel(guild, key)
        except Exception:  # settings unavailable: fall through to Discord's own channels
            channel = None
        if _can_post(channel, guild):
            yield key, channel
    if _can_post(guild.public_updates_channel, guild):
        yield 'community_updates', guild.public_updates_channel
    if guild.owner is not None:
        yield 'owner_dm', guild.owner
    if _can_post(guild.system_channel, guild):
        yield 'system_channel', guild.system_channel


def off_view(guild_id: int, modules: list[tuple[str, str]], page: str = '') -> nextcord.ui.View:
    """Dashboard link plus one "Turn off" button per (module id, label)."""
    view = nextcord.ui.View(timeout=None)
    view.add_item(nextcord.ui.Button(label='Open dashboard', url=dashboard_url(guild_id, page)))
    for module, label in modules:
        view.add_item(
            nextcord.ui.Button(
                label=f'Turn off {label}',
                style=nextcord.ButtonStyle.secondary,
                custom_id=f'{OFF_PREFIX}{module}:{guild_id}',
            )
        )
    return view


async def mark_sent(guild_id: int, notice: str, destination: str) -> None:
    """Record a notice as delivered (for notices folded into another message)."""
    await db.execute(
        'INSERT INTO guild_feature_notices (guild_id, notice, destination) VALUES ($1, $2, $3) '
        'ON CONFLICT (guild_id, notice) DO NOTHING',
        guild_id,
        notice,
        destination,
    )


async def notify_once(
    guild: nextcord.Guild, notice: str, embed: nextcord.Embed, view: nextcord.ui.View | None = None
) -> bool:
    """Send a notice to the server's admins unless it was sent before. Returns True when sent now."""
    if await already_sent(guild.id, notice):
        return False
    async for destination, target in _destinations(guild):
        if destination == 'owner_dm':
            outcome = await outbound.dm(target, kind='feature_notice', embed=embed, view=view, essential=True)
        else:
            outcome = await outbound.send(
                target, kind='feature_notice', guild_id=guild.id, embed=embed, view=view, essential=True
            )
        if outcome.ok:
            await db.execute(
                'INSERT INTO guild_feature_notices (guild_id, notice, destination) VALUES ($1, $2, $3) '
                'ON CONFLICT (guild_id, notice) DO NOTHING',
                guild.id,
                notice,
                destination,
            )
            logger.info('Sent %s notice to guild %s via %s', notice, guild.id, destination)
            return True
    logger.warning('No way to tell guild %s about %s', guild.id, notice)
    return False


async def disable_module(guild_id: int, module: str, actor_id: int) -> bool:
    """Turn one module off the way the dashboard does (audited, cache NOTIFY). True if it changed."""
    async with db.transaction() as conn:
        await conn.execute(
            'INSERT INTO guild_modules (guild_id) VALUES ($1) ON CONFLICT (guild_id) DO NOTHING', guild_id
        )
        row = await conn.fetchrow('SELECT disabled FROM guild_modules WHERE guild_id = $1 FOR UPDATE', guild_id)
        disabled = set(row['disabled'] or [])
        if module in disabled:
            return False
        disabled.add(module)
        await conn.execute(
            'UPDATE guild_modules SET disabled = $2, version = version + 1, updated_by = $3, '
            'updated_at = clock_timestamp() WHERE guild_id = $1',
            guild_id,
            sorted(disabled),
            actor_id,
        )
        await conn.execute(
            'INSERT INTO audit_logs (user_id, action, details, guild_id, severity) '
            "VALUES ($1, 'feature_notice_module_off', $2::jsonb, $3, 'info')",
            str(actor_id),
            json.dumps({'source': 'discord', 'changes': {module: {'from': True, 'to': False}}}),
            str(guild_id),
        )
        await conn.execute("SELECT pg_notify('veka_cache', $1)", f'modules:{guild_id}')
    return True


async def handle_off_button(interaction: nextcord.Interaction) -> bool:
    """Handle a "Turn off" press from any notice. Returns True when the interaction was ours."""
    data: dict = dict(interaction.data or {})
    custom_id = str(data.get('custom_id', ''))
    if not custom_id.startswith(OFF_PREFIX):
        return False
    try:
        module, guild_raw = custom_id[len(OFF_PREFIX) :].rsplit(':', 1)
        guild_id = int(guild_raw)
    except ValueError:
        return True
    guild = interaction.client.get_guild(guild_id)
    member = guild.get_member(interaction.user.id) if guild else None
    if member is None or not (member.guild_permissions.manage_guild or member == guild.owner):
        await interaction.response.send_message(
            'Only members with Manage Server in that server can turn this off.', ephemeral=True
        )
        return True
    if module in OFF_SETTINGS:
        label = OFF_SETTINGS[module]
        current = await guild_settings_service.get_settings(guild_id)
        changed = bool(getattr(current, module))
        if changed:
            await guild_settings_service.update_settings(guild_id, **{module: False})
            await db.execute(
                'INSERT INTO audit_logs (user_id, action, details, guild_id, severity) '
                "VALUES ($1, 'feature_notice_setting_off', $2::jsonb, $3, 'info')",
                str(interaction.user.id),
                json.dumps({'source': 'discord', 'changes': {module: {'from': True, 'to': False}}}),
                str(guild_id),
            )
    else:
        from src.services.module_registry import REGISTRY

        if module not in REGISTRY or REGISTRY[module].locked:
            await interaction.response.send_message('This feature cannot be turned off here.', ephemeral=True)
            return True
        changed = await disable_module(guild_id, module, interaction.user.id)
        label = REGISTRY[module].label
    await interaction.response.send_message(
        f'{label} is now off in {guild.name}. Turn it back on any time in the dashboard.'
        if changed
        else f'{label} was already off. Turn it back on any time in the dashboard.',
        ephemeral=True,
    )
    return True
