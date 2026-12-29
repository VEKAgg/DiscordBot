"""Dashboard campaign controls and self-service subscription management."""

import json
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from src.api.auth import GuildAccess, Principal, current_user, guild_access
from src.api.discord_client import ADMINISTRATOR
from src.api.errors import ApiError
from src.api.pagination import cursor_id, decode_cursor, encode_cursor, limit_param
from src.api.routes.guilds import _json_list
from src.api.routes.modules import require_enabled
from src.database.database import db
from src.services import dm_announcements as dm
from src.services.privacy_service import _audit_and_notify

router = APIRouter(tags=['dm-announcements'])
BASE = '/guilds/{guild_id}/dm-announcements'
CAMPAIGNS = BASE + '/campaigns'
ITEM = CAMPAIGNS + '/{campaign_id}'
PREFERENCES = '/me/dm-preferences'
CampaignId = Annotated[int, Path(gt=0, lt=2**31)]
Snowflake = Annotated[str, Field(pattern=r'^[1-9][0-9]{0,18}$')]
Admin = Annotated[GuildAccess, guild_access(ADMINISTRATOR, fresh=True)]
User = Annotated[Principal, Depends(current_user)]


class CampaignRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    audience: Literal['members', 'role', 'inactive', 'former']
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=2000)
    role_id: Snowflake | None = None
    inactive_days: StrictInt | None = Field(default=None, ge=7, le=365)
    link_url: str | None = Field(default=None, max_length=500)
    post_channel_id: Snowflake | None = None


class Confirmation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    reachable: StrictInt = Field(gt=0, lt=2**31)


@router.get(BASE + '/summary')
async def summary(access: GuildAccess = guild_access()) -> dict:
    return await dm.summary(access.guild_id)


@router.get(CAMPAIGNS)
async def list_campaigns(
    cursor: str | None = None, limit: int = Depends(limit_param), access: GuildAccess = guild_access()
) -> dict:
    before = cursor_id(decode_cursor(cursor))
    rows = await dm.list_campaigns(access.guild_id, before_id=before, limit=limit + 1)
    return {
        'items': [dm.serialize_campaign(row) for row in rows[:limit]],
        'next_cursor': encode_cursor({'id': rows[limit - 1]['id']}) if len(rows) > limit else None,
    }


@router.get(ITEM)
async def get_campaign(campaign_id: CampaignId, access: GuildAccess = guild_access()) -> dict:
    row = await dm.get_campaign(access.guild_id, campaign_id)
    if row is None:
        raise ApiError(404, 'not_found', 'Campaign not found.')
    return dm.serialize_campaign(row)


@asynccontextmanager
async def _mutation(access: GuildAccess, action: str):
    try:
        async with db.transaction() as conn:
            # Safety controls remain available even when the module is off.
            if action not in ('cancel', 'pause'):
                await require_enabled(conn, access.guild_id, 'dm_announcements')
            yield conn
    except dm.CampaignError as exc:
        status = {'not_found': 404, 'not_requester': 403, 'invalid_campaign': 422}.get(exc.code, 409)
        raise ApiError(status, exc.code, exc.message, jsonable_encoder(exc.details)) from exc


async def _record(conn, access: GuildAccess, action: str, row) -> dict:
    await conn.execute(
        """INSERT INTO audit_logs (user_id, action, details, guild_id, severity)
           VALUES ($1, $2, $3::jsonb, $4, 'warning')""",
        access.principal.audit_actor,
        f'dashboard_dm_campaign_{action}',
        json.dumps({'source': 'dashboard', 'campaign_id': row['id']}),
        str(access.guild_id),
    )
    await conn.execute("SELECT pg_notify('veka_cache', $1)", f'dm_campaign:{row["id"]}')
    return dm.serialize_campaign(row)


@router.post(CAMPAIGNS, status_code=202)
async def create_campaign(body: CampaignRequest, access: Admin) -> dict:
    actor = access.principal.user_id
    assert actor is not None
    role, channel = body.role_id, body.post_channel_id
    if role and (int(role) >= 2**63 or not any(r['id'] == role for r in _json_list(access.snapshot['roles']))):
        raise ApiError(422, 'invalid_campaign', 'Choose a role from this server.')
    if channel and (
        int(channel) >= 2**63
        or not any(
            c['id'] == channel and c['type'] in ('text', 'news') for c in _json_list(access.snapshot['channels'])
        )
    ):
        raise ApiError(422, 'invalid_campaign', 'Choose a text or announcement channel from this server.')
    async with _mutation(access, 'create') as conn:
        row = await dm.create_campaign(
            conn,
            guild_id=access.guild_id,
            actor_id=actor,
            source='dashboard',
            audience=body.audience,
            title=body.title,
            body=body.body,
            role_id=int(role) if role else None,
            inactive_days=body.inactive_days,
            link_url=body.link_url,
            post_channel_id=int(channel) if channel else None,
        )
        return await _record(conn, access, 'create', row)


@router.post(ITEM + '/confirm')
async def confirm_campaign(campaign_id: CampaignId, body: Confirmation, access: Admin) -> dict:
    actor = access.principal.user_id
    assert actor is not None
    async with _mutation(access, 'confirm') as conn:
        row = await dm.confirm_campaign(conn, access.guild_id, campaign_id, actor, body.reachable)
        return await _record(conn, access, 'confirm', row)


@router.post(ITEM + '/pause')
async def pause_campaign(campaign_id: CampaignId, access: Admin) -> dict:
    async with _mutation(access, 'pause') as conn:
        row = await dm.pause_campaign(conn, access.guild_id, campaign_id)
        return await _record(conn, access, 'pause', row)


@router.post(ITEM + '/resume')
async def resume_campaign(campaign_id: CampaignId, access: Admin) -> dict:
    async with _mutation(access, 'resume') as conn:
        row = await dm.resume_campaign(conn, access.guild_id, campaign_id)
        return await _record(conn, access, 'resume', row)


@router.post(ITEM + '/cancel')
async def cancel_campaign(campaign_id: CampaignId, access: Admin) -> dict:
    async with _mutation(access, 'cancel') as conn:
        row = await dm.cancel_campaign(conn, access.guild_id, campaign_id)
        return await _record(conn, access, 'cancel', row)


class PreferenceUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    stopped: StrictBool


@router.get(PREFERENCES)
async def preferences(principal: User, response: Response) -> dict:
    assert principal.user_id is not None
    response.headers['Cache-Control'] = 'private, no-store'
    prefs = await dm.member_preferences(principal.user_id)
    return {
        'stopped_everywhere': prefs['stopped_everywhere'],
        'items': [
            {
                'guild_id': str(row['guild_id']),
                'guild_name': row['guild_name'],
                'stopped': row['stopped'],
                'include_after_leaving': row['include_after_leaving'],
                'left_at': row['left_at'],
                'changed_at': row['changed_at'],
            }
            for row in prefs['items']
        ],
    }


@router.put(PREFERENCES + '/{guild_id}', status_code=204)
async def update_preference(body: PreferenceUpdate, principal: User, guild_id: int = Path(ge=0, lt=2**63)) -> Response:
    uid = principal.user_id
    assert uid is not None and principal.identity is not None
    async with db.transaction() as conn:
        # Allow former members to stop, but never let arbitrary IDs become a guild directory.
        if guild_id and guild_id not in principal.identity.guilds:
            known = await conn.fetchval(
                """SELECT EXISTS (SELECT 1 FROM dm_preferences WHERE guild_id = $1 AND user_id = $2)
                       OR EXISTS (SELECT 1 FROM dm_departures WHERE guild_id = $1 AND user_id = $2)
                       OR EXISTS (SELECT 1 FROM dm_campaign_recipients r JOIN dm_campaigns c ON c.id = r.campaign_id
                                  WHERE c.guild_id = $1 AND r.user_id = $2)""",
                guild_id,
                uid,
            )
            if not known:
                raise ApiError(404, 'not_found', 'No DM preference for this server.')
        await dm.set_stopped(conn, uid, guild_id, body.stopped)
        await _audit_and_notify(
            conn,
            str(uid),
            'dm_preference_changed',
            'dashboard',
            {'everywhere': guild_id == 0, 'stopped': body.stopped},
        )
    return Response(status_code=204)
