"""Ingestion diagnostics, private image delivery and per-channel pick-up switches.

Moderation belongs to core's admin API. This API cannot approve or edit a
canonical listing, and never grants public access to imported source images.
Channel switches are recorded here and applied to core by the bot, which owns the
core credentials; this process never calls core.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from src.api.auth import GuildAccess, Principal, bot_in_guild, current_user, guild_access
from src.api.discord_client import MANAGE_GUILD
from src.api.errors import ApiError
from src.api.pagination import decode_cursor, encode_cursor, limit_param
from src.database.database import db
from src.services.marketplace_images import image_store

router = APIRouter(tags=['marketplace'])
ListingID = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9_-]{1,64}$')]


def _out(row) -> dict:
    result = dict(row)
    result['price'] = format(row['price'], '.2f') if row['price'] is not None else None
    result['images'] = [image_store.url_for(row['id'], position) for position in range(row['image_count'])]
    return result


@router.get('/guilds/{guild_id}/marketplace/listings')
async def listings(
    status: Literal[
        'draft', 'pending_review', 'active', 'reserved', 'archived', 'withdrawn', 'removed', 'sold', 'expired'
    ]
    | None = None,
    source: Literal['command', 'forum', 'text'] | None = None,
    cursor: str | None = None,
    limit: int = Depends(limit_param),
    access: GuildAccess = guild_access(MANAGE_GUILD),
) -> dict:
    after = decode_cursor(cursor)
    after_id = after.get('id') if after else None
    if after is not None and (not isinstance(after_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', after_id)):
        raise ApiError(422, 'invalid_cursor', 'Invalid cursor.')
    rows = await db.fetch(
        'SELECT l.id,l.title,l.description,l.price,l.currency,l.condition,l.status,l.source,l.image_missing,l.created_at,l.updated_at, '
        '(SELECT count(*) FROM marketplace_listing_images i WHERE i.listing_id=l.id) AS image_count '
        'FROM marketplace_listings l WHERE l.guild_id=$1 '
        'AND ($2::text IS NULL OR l.status=$2) AND ($3::text IS NULL OR l.source=$3) '
        'AND ($4::text IS NULL OR l.id<$4) ORDER BY l.id DESC LIMIT $5',
        access.guild_id,
        status,
        source,
        after_id,
        limit + 1,
    )
    return {
        'items': [_out(row) for row in rows[:limit]],
        'next_cursor': encode_cursor({'id': rows[limit - 1]['id']}) if len(rows) > limit else None,
    }


@router.get('/marketplace/listings/{listing_id}/images/{image_ref}')
async def listing_image(
    listing_id: ListingID, image_ref: str, request: Request, principal: Principal = Depends(current_user)
) -> Response:
    row = await db.fetch_one(
        'SELECT l.guild_id,u.discord_id FROM marketplace_listings l JOIN users u ON u.id=l.seller_id WHERE l.id=$1',
        listing_id,
    )
    if row is None:
        raise ApiError(404, 'not_found', 'Image not found.')
    if str(principal.user_id) != row['discord_id']:
        assert principal.identity is not None
        member = principal.identity.guilds.get(row['guild_id'])
        if member is None or not member.has(MANAGE_GUILD):
            raise ApiError(404, 'not_found', 'Image not found.')
        await bot_in_guild(row['guild_id'])
    if image_ref in {str(i) for i in range(8)}:
        image = await image_store.get(listing_id, int(image_ref))
    elif re.fullmatch(r'[0-9a-f]{64}', image_ref):
        image = None
        for position in range(8):
            candidate = await image_store.get(listing_id, position)
            if candidate is not None and candidate.sha256 == image_ref:
                image = candidate
                break
    else:
        raise ApiError(422, 'invalid_image', 'Use image position 0–7 or a SHA-256 digest.')
    if image is None:
        raise ApiError(404, 'not_found', 'Image not found.')
    etag = f'"{image.sha256}"'
    headers = {
        'ETag': etag,
        'Cache-Control': 'private, no-store',
        'X-Content-Type-Options': 'nosniff',
        'Vary': 'Authorization',
    }
    if request.headers.get('if-none-match') == etag:
        return Response(status_code=304, headers=headers)
    return Response(image.data, media_type=image.content_type, headers=headers)


_PICKUP_TYPES = {'text': 'text', 'news': 'text', 'forum': 'forum'}


def _decoded(value):
    return json.loads(value) if isinstance(value, str) else value


@router.get('/guilds/{guild_id}/marketplace/channels')
async def pickup_channels(access: GuildAccess = guild_access(MANAGE_GUILD)) -> dict:
    """Channels VEKA picks listings up from in this server, plus the ones it could."""
    snapshot = _decoded(access.snapshot['channels']) or []
    names = {str(c['id']): c for c in snapshot}
    bindings = {
        str(r['channel_id']): _decoded(r['body'])
        for r in await db.fetch(
            'SELECT channel_id, body FROM marketplace_core_bindings WHERE guild_id=$1', access.guild_id
        )
    }
    requests = {
        str(r['channel_id']): r
        for r in await db.fetch(
            'SELECT channel_id, body, applied_at, error, requested_at FROM marketplace_binding_requests WHERE guild_id=$1',
            access.guild_id,
        )
    }
    communities = await db.fetchval('SELECT body FROM marketplace_core_communities WHERE id')
    communities = _decoded(communities) if communities else {'items': [], 'default': ''}
    items = []
    for channel_id, channel in names.items():
        mode = _PICKUP_TYPES.get(str(channel.get('type')))
        if mode is None:
            continue
        binding = bindings.get(channel_id)
        request = requests.get(channel_id)
        items.append(
            {
                'channel_id': channel_id,
                'name': channel.get('name'),
                'mode': mode,
                'connected': binding is not None,
                'enabled': bool(binding and binding.get('enabled')),
                'public': bool(binding and binding.get('public_syndication_enabled')),
                'publish': bool(binding and binding.get('publication_enabled')),
                'community_id': binding.get('community_id') if binding else None,
                'pending': bool(request and request['applied_at'] is None),
                'error': request['error'] if request else None,
            }
        )
    # Connected channels first, then by name.
    items.sort(key=lambda i: (not i['connected'], str(i['name'] or '')))
    return {
        'items': items,
        'communities': communities.get('items', []),
        'default_community': communities.get('default', ''),
    }


class PickupPatch(BaseModel):
    """Omitted = unchanged."""

    model_config = ConfigDict(extra='forbid', strict=True)

    enabled: bool | None = None
    public: bool | None = None
    publish: bool | None = None
    community: Annotated[str, StringConstraints(pattern=r'^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$')] | None = Field(
        default=None
    )


@router.put('/guilds/{guild_id}/marketplace/channels/{channel_id}')
async def set_pickup_channel(
    channel_id: Annotated[str, StringConstraints(pattern=r'^[1-9][0-9]{4,19}$')],
    patch: PickupPatch,
    access: GuildAccess = guild_access(MANAGE_GUILD, fresh=True),
) -> dict:
    snapshot = _decoded(access.snapshot['channels']) or []
    channel = next((c for c in snapshot if str(c['id']) == channel_id), None)
    mode = _PICKUP_TYPES.get(str(channel.get('type'))) if channel else None
    if mode is None:
        raise ApiError(422, 'invalid_channel', 'Choose a text or forum channel in this server.')
    body = {
        k: v
        for k, v in {
            'enabled': patch.enabled,
            'public_syndication_enabled': patch.public,
            'publication_enabled': patch.publish,
            'community': patch.community,
        }.items()
        if v is not None
    }
    if not body:
        raise ApiError(422, 'empty_change', 'Nothing to change.')
    async with db.transaction() as conn:
        await conn.execute(
            'INSERT INTO marketplace_binding_requests (guild_id, channel_id, mode, body, requested_by) '
            'VALUES ($1, $2, $3, $4::jsonb, $5) ON CONFLICT (guild_id, channel_id) DO UPDATE SET mode = EXCLUDED.mode, '
            # Merge only with a change not yet sent; an applied one must not be re-sent over staff edits.
            'body = CASE WHEN marketplace_binding_requests.applied_at IS NULL '
            'THEN marketplace_binding_requests.body || EXCLUDED.body ELSE EXCLUDED.body END, '
            'requested_by = EXCLUDED.requested_by, '
            'requested_at = clock_timestamp(), applied_at = NULL, error = NULL',
            access.guild_id,
            int(channel_id),
            mode,
            json.dumps(body),
            int(access.principal.audit_actor),
        )
        await conn.execute(
            'INSERT INTO audit_logs (user_id, action, details, guild_id, severity) '
            "VALUES ($1, 'dashboard_marketplace_changed', $2::jsonb, $3, 'info')",
            access.principal.audit_actor,
            json.dumps({'source': 'dashboard', 'channel_id': channel_id, 'changes': body}),
            str(access.guild_id),
        )
    return {'pending': True}
