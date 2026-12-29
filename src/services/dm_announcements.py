"""DM announcements: member choices, campaigns, sending limits and the dispatch queue.

Shared by the bot and the dashboard API, so nothing here imports Discord. Functions that change state take
``conn``: the caller owns the transaction and adds its audit row and NOTIFY to it.

Members are included by default, and so is one message after they leave (owner decisions 2026-12-29). They can
stop at any time, and a stop is permanent until the member subscribes again. People who were kicked or banned are
never invited back. The limits below protect the bot's standing with Discord. They are product limits, not a Discord
allowance, and nothing here may work around Discord's own protections.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from src.database.database import db

MODULE = 'dm_announcements'
AUDIENCES = ('members', 'role', 'inactive', 'former')
ACTIVE_STATUSES = ('requested', 'awaiting_confirmation', 'running', 'paused')
EVERYWHERE = 0  # guild_id of the "every server" preference row

DAILY_CAP_CEILING = 500


def _daily_cap() -> int:
    raw = os.getenv('DM_CAMPAIGN_DAILY_CAP', '').strip()
    return max(1, min(int(raw), DAILY_CAP_CEILING)) if raw.isdigit() else 100


DAILY_CAP = _daily_cap()  # attempts per rolling 24 h, all servers together
MIN_INTERVAL_SECONDS = 20  # between two campaign DMs, all servers together
GUILD_COOLDOWN = timedelta(hours=24)
FORMER_COOLDOWN = timedelta(days=30)
FORMER_WINDOW = timedelta(days=90)  # how long after leaving someone may still be contacted, once
MEMBER_COOLDOWN = timedelta(hours=24)  # one campaign DM per person, whichever server it is from
DEPARTURE_SETTLE = timedelta(minutes=10)  # time for Discord to report that a departure was a kick or ban
LEFT_LIST_PER_DAY = 10  # people an administrator may be shown per server and rolling 24 h, to write to personally
CLOSED_DM_MEMORY = timedelta(days=30)
CAMPAIGN_LIFETIME = timedelta(days=30)
MAX_CONSECUTIVE_FAILURES = 5
STOP_RATE_MIN_SENT = 20
STOP_RATE_LIMIT = 0.10


class CampaignError(Exception):
    """A refusal with a stable code. The message is safe to show."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


@dataclass(frozen=True)
class Claim:
    """One recipient reserved for sending. The attempt is already counted."""

    campaign: Any
    user_id: int
    log_id: int


# ------------------------------------------------------------------ member choices


async def member_preferences(user_id: int) -> dict[str, Any]:
    rows = await db.fetch(
        """SELECT guild_id, s.name AS guild_name, p.stopped_at, d.left_at,
                  COALESCE(d.used_at IS NULL AND d.left_at > NOW() - $2::interval, FALSE) AS after_leaving,
                  COALESCE(p.changed_at, d.left_at) AS changed_at
           FROM (SELECT * FROM dm_preferences WHERE user_id = $1) p
           FULL JOIN (SELECT * FROM dm_departures WHERE user_id = $1) d USING (guild_id)
           LEFT JOIN bot_guild_snapshot s USING (guild_id)
           ORDER BY changed_at DESC""",
        user_id,
        FORMER_WINDOW,
    )
    return {
        'stopped_everywhere': any(r['guild_id'] == EVERYWHERE and r['stopped_at'] for r in rows),
        'items': [
            {
                'guild_id': str(r['guild_id']),
                'guild_name': r['guild_name'],
                'stopped': r['stopped_at'] is not None,
                'include_after_leaving': r['after_leaving'],  # their one message after leaving is still unused
                'left_at': _iso(r['left_at']),
                'changed_at': _iso(r['changed_at']),
            }
            for r in rows
            if r['guild_id'] != EVERYWHERE
        ],
    }


_STOPPED_SQL = """SELECT stopped_at IS NOT NULL FROM dm_preferences
                  WHERE user_id = $1 AND guild_id IN ($2, 0) ORDER BY guild_id DESC LIMIT 1"""


async def is_stopped(user_id: int, guild_id: int) -> bool:
    return bool(await db.fetchval(_STOPPED_SQL, user_id, guild_id))


async def _lock_member(conn, user_id: int) -> None:
    """Apply one member's choices in order, so "stop everywhere" cannot miss a choice saved at the same time."""
    await conn.execute('SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))', f'dm_member:{user_id}')


async def set_stopped(conn, user_id: int, guild_id: int, stopped: bool) -> None:
    """Stop or resume announcements from one server, or from every server with ``EVERYWHERE``.

    Queued messages need no clean-up: ``claim_recipient`` reads the choice, under the same lock, before each DM.
    """
    await _lock_member(conn, user_id)
    await conn.execute(
        """INSERT INTO dm_preferences (guild_id, user_id, stopped_at)
           VALUES ($1, $2, CASE WHEN $3::boolean THEN clock_timestamp() END)
           ON CONFLICT (guild_id, user_id) DO UPDATE
           SET stopped_at = EXCLUDED.stopped_at, changed_at = clock_timestamp()""",
        guild_id,
        user_id,
        stopped,
    )
    if not stopped:
        return
    await conn.execute(
        'DELETE FROM dm_departures WHERE user_id = $1 AND $2::bigint IN (0, guild_id)', user_id, guild_id
    )
    if guild_id == EVERYWHERE:
        await conn.execute(
            """UPDATE dm_preferences SET stopped_at = COALESCE(stopped_at, clock_timestamp()),
                   changed_at = clock_timestamp()
               WHERE user_id = $1""",
            user_id,
        )


async def record_stop_after(conn, campaign_id: int, user_id: int) -> None:
    """Count a Stop pressed on a delivered announcement, and pause the campaign if many people stop."""
    first = await conn.fetchval(
        """UPDATE dm_campaign_recipients SET stopped_after = TRUE
           WHERE campaign_id = $1 AND user_id = $2 AND NOT stopped_after AND status IN ('sending', 'sent')
           RETURNING 1""",
        campaign_id,
        user_id,
    )
    if first:
        await conn.execute('UPDATE dm_campaigns SET stops = stops + 1 WHERE id = $1', campaign_id)
        await _pause_if_many_stops(conn, campaign_id)


async def _pause_if_many_stops(conn, campaign_id: int) -> None:
    await conn.execute(
        """UPDATE dm_campaigns SET status = 'paused', error = 'many_stops'
           WHERE id = $1 AND status = 'running' AND sent >= $2
             AND stops - stops_acknowledged >= GREATEST(1, sent * $3::float8)""",
        campaign_id,
        STOP_RATE_MIN_SENT,
        STOP_RATE_LIMIT,
    )


async def member_left(guild_id: int, user_id: int, joined_at: datetime | None) -> None:
    """Remember someone who left, so they can get one message. People who stopped are not remembered.

    Safe to repeat: a known departure starts over only if the person had joined again after it.
    """
    async with db.transaction() as conn:
        await _lock_member(conn, user_id)
        if await conn.fetchval(_STOPPED_SQL, user_id, guild_id):
            return
        await conn.execute(
            """INSERT INTO dm_departures (guild_id, user_id, joined_at) VALUES ($1, $2, $3)
               ON CONFLICT (guild_id, user_id) DO UPDATE
               SET joined_at = EXCLUDED.joined_at, left_at = clock_timestamp(), used_at = NULL
               WHERE EXCLUDED.joined_at > dm_departures.left_at""",
            guild_id,
            user_id,
            joined_at,
        )


async def member_joined(guild_id: int, user_id: int) -> None:
    await db.execute('DELETE FROM dm_departures WHERE guild_id = $1 AND user_id = $2', guild_id, user_id)


async def member_removed(guild_id: int, user_id: int, *, remember: bool) -> None:
    """Kicked or banned: never invite them back. Works whether Discord reports this before or after the leave.

    ``remember`` stores the removal in case the leave is still to come. Without it only a known departure changes.
    """
    async with db.transaction() as conn:
        await _lock_member(conn, user_id)
        await conn.execute(
            'UPDATE dm_departures SET used_at = clock_timestamp() WHERE guild_id = $1 AND user_id = $2',
            guild_id,
            user_id,
        )
        if remember and not await conn.fetchval(_STOPPED_SQL, user_id, guild_id):
            await conn.execute(
                """INSERT INTO dm_departures (guild_id, user_id, used_at) VALUES ($1, $2, clock_timestamp())
                   ON CONFLICT (guild_id, user_id) DO NOTHING""",
                guild_id,
                user_id,
            )


# ------------------------------------------------------------------ campaigns


def _validated_link(link_url: str | None) -> str | None:
    link = (link_url or '').strip()
    if not link:
        return None
    try:
        parts = urlsplit(link)
        valid = parts.scheme == 'https' and bool(parts.hostname) and not parts.username and len(link) <= 500
    except ValueError:
        valid = False
    if not valid or any(c.isspace() for c in link):
        raise CampaignError('invalid_campaign', 'The link must be a full https:// address.')
    return link


async def _cooldown_until(conn, guild_id: int, audience: str) -> datetime | None:
    """When this server may send again, or None if it may now. Counted from the first DM of a campaign."""
    row = await conn.fetchrow(
        """SELECT MAX(first_dispatch_at) AS any_at,
                  MAX(first_dispatch_at) FILTER (WHERE audience = 'former') AS former_at
           FROM dm_campaigns WHERE guild_id = $1""",
        guild_id,
    )
    until = [row['any_at'] + GUILD_COOLDOWN] if row and row['any_at'] else []
    if audience == 'former' and row and row['former_at']:
        until.append(row['former_at'] + FORMER_COOLDOWN)
    latest = max(until, default=None)
    return latest if latest and latest > datetime.now(UTC) else None


async def create_campaign(
    conn,
    *,
    guild_id: int,
    actor_id: int,
    source: str,
    audience: str,
    title: str,
    body: str,
    role_id: int | None = None,
    inactive_days: int | None = None,
    link_url: str | None = None,
    post_channel_id: int | None = None,
):
    """Store a request. The bot then freezes the recipients and asks for confirmation."""
    title, body = title.strip(), body.strip()
    if audience not in AUDIENCES:
        raise CampaignError('invalid_campaign', 'Unknown audience.')
    if not title or len(title) > 200 or not body or len(body) > 2000:
        raise CampaignError('invalid_campaign', 'Add a title (up to 200 characters) and a message (up to 2000).')
    if (audience == 'role') != (role_id is not None):
        raise CampaignError('invalid_campaign', 'Choose a role for a role announcement, and only for that.')
    if audience == 'inactive':
        if inactive_days is None or not 7 <= inactive_days <= 365:
            raise CampaignError('invalid_campaign', 'Choose between 7 and 365 days of inactivity.')
    elif inactive_days is not None:
        raise CampaignError('invalid_campaign', 'Days of inactivity only apply to the inactive audience.')
    link = _validated_link(link_url)

    await conn.execute('SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))', f'dm_campaign:{guild_id}')
    await conn.execute(
        """UPDATE dm_campaigns SET status = 'cancelled', error = 'expired', completed_at = clock_timestamp()
           WHERE guild_id = $1 AND status IN ('requested', 'awaiting_confirmation') AND expires_at <= NOW()""",
        guild_id,
    )
    busy = await conn.fetchval(
        'SELECT id FROM dm_campaigns WHERE guild_id = $1 AND status = ANY($2::text[]) LIMIT 1',
        guild_id,
        list(ACTIVE_STATUSES),
    )
    if busy:
        raise CampaignError(
            'job_in_progress', 'This server already has an announcement in progress.', {'campaign_id': busy}
        )
    until = await _cooldown_until(conn, guild_id, audience)
    if until:
        raise CampaignError(
            'cooldown',
            f'The next announcement can be sent after {until:%Y-%m-%d %H:%M} UTC.',
            {'next_allowed_at': until.isoformat()},
        )
    return await conn.fetchrow(
        """INSERT INTO dm_campaigns (guild_id, created_by, source, audience, role_id, inactive_days, title, body,
                                     link_url, post_channel_id)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) RETURNING *""",
        guild_id,
        actor_id,
        source,
        audience,
        role_id,
        inactive_days,
        title,
        body,
        link,
        post_channel_id,
    )


async def _locked(conn, guild_id: int, campaign_id: int):
    row = await conn.fetchrow(
        'SELECT * FROM dm_campaigns WHERE id = $1 AND guild_id = $2 FOR UPDATE', campaign_id, guild_id
    )
    if row is None:
        raise CampaignError('not_found', 'Announcement not found.')
    return row


async def _lock_switches(conn, guild_id: int) -> list[str]:
    """The server's disabled features, locked so a switch-off cannot slip in before the send.

    Always taken before the campaign row, here and in the API: the opposite order can deadlock.
    """
    await conn.execute('INSERT INTO guild_modules (guild_id) VALUES ($1) ON CONFLICT (guild_id) DO NOTHING', guild_id)
    return await conn.fetchval('SELECT disabled FROM guild_modules WHERE guild_id = $1 FOR SHARE', guild_id) or []


def _allowed(disabled: list[str], audience: str) -> bool:
    return MODULE not in disabled and not (audience == 'inactive' and 'activity' in disabled)


async def _require_sending_allowed(conn, disabled: list[str], campaign) -> None:
    if not _allowed(disabled, campaign['audience']):
        needs = ' (quiet members also need the Activity feature)' if campaign['audience'] == 'inactive' else ''
        raise CampaignError('module_disabled', f'DM announcements are turned off in this server{needs}.')
    if await conn.fetchval('SELECT hold_reason FROM dm_dispatch_state WHERE id = 1'):
        raise CampaignError('discord_hold', 'Sending is on hold for the whole bot. A bot operator has to release it.')


def _bad_status(row) -> CampaignError:
    return CampaignError(
        'bad_status',
        f'This announcement is {row["status"].replace("_", " ")}, so that is not possible.',
        {'status': row['status']},
    )


async def confirm_campaign(conn, guild_id: int, campaign_id: int, actor_id: int, reachable: int):
    disabled = await _lock_switches(conn, guild_id)
    row = await _locked(conn, guild_id, campaign_id)
    if row['created_by'] != actor_id:
        raise CampaignError('not_requester', 'Only the person who wrote this announcement can confirm it.')
    if row['status'] != 'awaiting_confirmation':
        raise _bad_status(row)
    if row['expires_at'] <= datetime.now(UTC):
        raise CampaignError('expired', 'This preview has expired. Start again.')
    if row['reachable'] != reachable:
        raise CampaignError('count_changed', 'The number of people changed.', {'reachable': row['reachable']})
    await _require_sending_allowed(conn, disabled, row)
    return await conn.fetchrow(
        """UPDATE dm_campaigns SET status = 'running', started_at = clock_timestamp(),
               expires_at = clock_timestamp() + $2::interval
           WHERE id = $1 RETURNING *""",
        campaign_id,
        CAMPAIGN_LIFETIME,
    )


async def pause_campaign(conn, guild_id: int, campaign_id: int):
    row = await _locked(conn, guild_id, campaign_id)
    if row['status'] != 'running':
        raise _bad_status(row)
    return await conn.fetchrow(
        "UPDATE dm_campaigns SET status = 'paused', error = NULL WHERE id = $1 RETURNING *", campaign_id
    )


async def resume_campaign(conn, guild_id: int, campaign_id: int):
    disabled = await _lock_switches(conn, guild_id)
    row = await _locked(conn, guild_id, campaign_id)
    if row['status'] != 'paused':
        raise _bad_status(row)
    await _require_sending_allowed(conn, disabled, row)
    return await conn.fetchrow(
        """UPDATE dm_campaigns SET status = 'running', error = NULL, consecutive_failures = 0,
               stops_acknowledged = stops
           WHERE id = $1 RETURNING *""",
        campaign_id,
    )


async def cancel_campaign(conn, guild_id: int, campaign_id: int):
    row = await _locked(conn, guild_id, campaign_id)
    if row['status'] not in ACTIVE_STATUSES:
        raise _bad_status(row)
    return await conn.fetchrow(
        """UPDATE dm_campaigns SET status = 'cancelled', error = NULL, completed_at = clock_timestamp()
           WHERE id = $1 RETURNING *""",
        campaign_id,
    )


async def get_campaign(guild_id: int, campaign_id: int):
    return await db.fetch_one('SELECT * FROM dm_campaigns WHERE id = $1 AND guild_id = $2', campaign_id, guild_id)


async def active_campaign(guild_id: int):
    return await db.fetch_one(
        'SELECT * FROM dm_campaigns WHERE guild_id = $1 AND status = ANY($2::text[])', guild_id, list(ACTIVE_STATUSES)
    )


async def list_campaigns(guild_id: int, *, before_id: int | None = None, limit: int = 20):
    return await db.fetch(
        """SELECT * FROM dm_campaigns WHERE guild_id = $1 AND ($2::int IS NULL OR id < $2)
           ORDER BY id DESC LIMIT $3""",
        guild_id,
        before_id,
        limit,
    )


async def summary(guild_id: int) -> dict[str, Any]:
    counts = await db.fetch_one(
        """SELECT (SELECT COUNT(*) FROM dm_preferences WHERE guild_id = $1 AND stopped_at IS NOT NULL) AS stopped,
                  (SELECT COUNT(*) FROM dm_departures
                   WHERE guild_id = $1 AND used_at IS NULL AND left_at > NOW() - $2::interval) AS former""",
        guild_id,
        FORMER_WINDOW,
    )
    async with db.transaction() as conn:
        next_any = await _cooldown_until(conn, guild_id, 'members')
        next_former = await _cooldown_until(conn, guild_id, 'former')
        hold = await conn.fetchval('SELECT hold_reason FROM dm_dispatch_state WHERE id = 1')
        members = await conn.fetchval('SELECT member_count FROM bot_guild_snapshot WHERE guild_id = $1', guild_id)
    return {
        'member_count': members,
        'stopped': counts['stopped'] if counts else 0,
        'former': counts['former'] if counts else 0,
        'next_allowed_at': _iso(next_any),
        'next_former_allowed_at': _iso(next_former),
        'limits': {'per_minute': 60 // MIN_INTERVAL_SECONDS, 'per_day': DAILY_CAP},
        'hold': hold,
    }


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value else None


def serialize_campaign(row) -> dict[str, Any]:
    def snowflake(key: str) -> str | None:
        return str(row[key]) if row[key] is not None else None

    return {
        'id': row['id'],
        'status': row['status'],
        'source': row['source'],
        'requested_by': snowflake('created_by'),
        'audience': row['audience'],
        'role_id': snowflake('role_id'),
        'inactive_days': row['inactive_days'],
        'title': row['title'],
        'body': row['body'],
        'link_url': row['link_url'],
        'post_channel_id': snowflake('post_channel_id'),
        'posted_at': _iso(row['posted_at']),
        'matched': row['matched'],
        'reachable': row['reachable'],
        'sent': row['sent'],
        'failed': row['failed'],
        'unreachable': row['unreachable'],
        'skipped': row['skipped'],
        'stops': row['stops'],
        'error': row['error'],
        'created_at': _iso(row['created_at']),
        'expires_at': _iso(row['expires_at']),
        'started_at': _iso(row['started_at']),
        'completed_at': _iso(row['completed_at']),
    }


# ------------------------------------------------------------------ bot side: preview


async def claim_preview(campaign_id: int):
    """Take a requested campaign for counting. A claim older than two minutes is considered abandoned."""
    return await db.fetch_one(
        """UPDATE dm_campaigns SET claimed_at = clock_timestamp()
           WHERE id = $1 AND status = 'requested' AND expires_at > NOW()
             AND (claimed_at IS NULL OR claimed_at < NOW() - INTERVAL '2 minutes')
           RETURNING *""",
        campaign_id,
    )


async def pending_previews() -> list[int]:
    """Requests from the dashboard. A Discord command counts its own, because it has to show the result."""
    rows = await db.fetch(
        """SELECT id FROM dm_campaigns
           WHERE status = 'requested' AND source = 'dashboard' AND expires_at > NOW() ORDER BY id"""
    )
    return [r['id'] for r in rows]


async def former_candidates(guild_id: int) -> list[int]:
    """People who left and can still get their one message, the latest first."""
    rows = await db.fetch(
        """SELECT user_id FROM dm_departures
           WHERE guild_id = $1 AND used_at IS NULL AND left_at > NOW() - $2::interval AND left_at < NOW() - $3::interval
           ORDER BY left_at DESC""",
        guild_id,
        FORMER_WINDOW,
        DEPARTURE_SETTLE,
    )
    return [r['user_id'] for r in rows]


async def left_list_remaining(guild_id: int, conn=None) -> int:
    """How many more people this server's administrators may be shown today. The audit log is the count."""
    shown = await (conn or db).fetchval(
        """SELECT COALESCE(SUM((details->>'count')::int), 0) FROM audit_logs
           WHERE guild_id = $1 AND action = 'dm_left_list_shown' AND created_at > NOW() - INTERVAL '24 hours'""",
        str(guild_id),
    )
    return max(0, LEFT_LIST_PER_DAY - shown)


async def take_left_list(
    conn, guild_id: int, actor_id: int, user_ids: list[int], still_allowed: Callable[[], bool]
) -> list[Any]:
    """Hand these people to an administrator who will write to them personally. Returns those still allowed.

    This uses up the one message after leaving, so nobody hears from both the bot and a person. ``still_allowed``
    is asked after every lock is held, because waiting for them can take a while.
    """
    await conn.execute('SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))', f'dm_left_list:{guild_id}')
    user_ids = sorted(user_ids[: await left_list_remaining(guild_id, conn)])
    for user_id in user_ids:  # the same lock as a Stop, a kick and a claim, so none of them can cross this list
        await _lock_member(conn, user_id)
    if not _allowed(await _lock_switches(conn, guild_id), 'former'):
        raise CampaignError('module_disabled', 'DM announcements are turned off in this server.')
    if not still_allowed():
        raise CampaignError('changed', 'Something changed in the server meanwhile. Try again.')
    rows = await conn.fetch(
        """UPDATE dm_departures SET used_at = clock_timestamp()
           WHERE guild_id = $1 AND user_id = ANY($2::bigint[]) AND used_at IS NULL
             AND left_at > NOW() - $3::interval AND left_at < NOW() - $4::interval
           RETURNING user_id, left_at""",
        guild_id,
        user_ids,
        FORMER_WINDOW,
        DEPARTURE_SETTLE,
    )
    if rows:
        await conn.execute(
            """INSERT INTO audit_logs (user_id, action, details, guild_id, severity)
               VALUES ($1, 'dm_left_list_shown', jsonb_build_object('source', 'discord', 'count', $2::int), $3, 'warning')""",
            str(actor_id),
            len(rows),
            str(guild_id),
        )
    return sorted(rows, key=lambda r: r['left_at'], reverse=True)


async def recently_active(guild_id: int, days: int, candidates: list[int]) -> set[int]:
    """Candidates with recorded activity here in the period, plus those whose activity is not recorded."""
    rows = await db.fetch(
        """SELECT c.id FROM unnest($3::bigint[]) AS c(id)
           WHERE EXISTS (SELECT 1 FROM user_activity_daily a WHERE a.guild_id = $1 AND a.user_id = c.id
                           AND a.activity_date > (NOW() AT TIME ZONE 'UTC')::date - $2::int)
              OR EXISTS (SELECT 1 FROM users u WHERE u.discord_id = c.id::text AND NOT u.presence_opt_in)""",
        guild_id,
        days,
        candidates,
    )
    return {r['id'] for r in rows}


async def has_activity_history(guild_id: int, days: int) -> bool:
    """Whether activity here goes back far enough to call anyone inactive for ``days``."""
    return bool(
        await db.fetchval(
            """SELECT EXISTS (SELECT 1 FROM user_activity_daily
                              WHERE guild_id = $1 AND activity_date <= (NOW() AT TIME ZONE 'UTC')::date - $2::int)""",
            guild_id,
            days,
        )
    )


async def without_refusals(guild_id: int, user_ids: list[int]) -> list[int]:
    """Drop everyone who stopped, whose DMs were closed recently, or who just got an announcement."""
    rows = await db.fetch(
        """SELECT u.id FROM unnest($2::bigint[]) WITH ORDINALITY AS u(id, position)
           LEFT JOIN dm_preferences here ON here.guild_id = $1 AND here.user_id = u.id
           LEFT JOIN dm_preferences everywhere ON everywhere.guild_id = 0 AND everywhere.user_id = u.id
           WHERE CASE WHEN here.user_id IS NOT NULL THEN here.stopped_at IS NULL
                      ELSE everywhere.stopped_at IS NULL END
             AND NOT EXISTS (SELECT 1 FROM dm_campaign_recipients r
                             WHERE r.user_id = u.id AND r.status = 'unreachable'
                               AND r.attempted_at > NOW() - $3::interval)
             AND NOT EXISTS (SELECT 1 FROM dm_dispatch_log l
                             WHERE l.user_id = u.id AND l.attempted_at > NOW() - $4::interval)
           ORDER BY (here.user_id IS NULL), u.position""",
        guild_id,
        user_ids,
        CLOSED_DM_MEMORY,
        MEMBER_COOLDOWN,
    )
    return [r['id'] for r in rows]


async def store_preview(campaign, matched: int, user_ids: list[int]):
    """Freeze the recipients. Returns the campaign, or None if it changed hands or was cancelled meanwhile."""
    async with db.transaction() as conn:
        owned = await conn.fetchval(
            """SELECT 1 FROM dm_campaigns WHERE id = $1 AND status = 'requested' AND claimed_at = $2 FOR UPDATE""",
            campaign['id'],
            campaign['claimed_at'],
        )
        if not owned:
            return None
        await conn.execute(
            """INSERT INTO dm_campaign_recipients (campaign_id, user_id)
               SELECT $1, id FROM unnest($2::bigint[]) AS u(id) ON CONFLICT DO NOTHING""",
            campaign['id'],
            user_ids,
        )
        return await conn.fetchrow(
            """UPDATE dm_campaigns SET matched = $2, reachable = $3,
                   status = CASE WHEN $3::int > 0 THEN 'awaiting_confirmation' ELSE 'failed' END,
                   error = CASE WHEN $3::int > 0 THEN NULL ELSE 'nobody_reachable' END,
                   completed_at = CASE WHEN $3::int > 0 THEN NULL ELSE clock_timestamp() END,
                   expires_at = clock_timestamp() + INTERVAL '15 minutes'
               WHERE id = $1 RETURNING *""",
            campaign['id'],
            matched,
            len(user_ids),
        )


async def fail_preview(campaign, error: str) -> None:
    """End a request that could not be counted, unless another claim took it over."""
    await db.execute(
        """UPDATE dm_campaigns SET status = 'failed', error = $3, completed_at = clock_timestamp()
           WHERE id = $1 AND status = 'requested' AND claimed_at = $2""",
        campaign['id'],
        campaign['claimed_at'],
        error,
    )


# ------------------------------------------------------------------ bot side: dispatch


async def recover_interrupted() -> None:
    """Close DMs whose result was never saved (crash, lost database). They may have arrived: never resend."""
    await db.execute(
        """WITH lost AS (
               UPDATE dm_campaign_recipients SET status = 'failed', reason = 'delivery_unknown'
               WHERE status = 'sending' AND attempted_at < NOW() - INTERVAL '10 minutes' RETURNING campaign_id),
           totals AS (SELECT campaign_id, COUNT(*) AS n FROM lost GROUP BY campaign_id)
           UPDATE dm_campaigns c SET failed = c.failed + t.n FROM totals t WHERE c.id = t.campaign_id"""
    )


async def finish_campaigns() -> list[Any]:
    """Expire stale campaigns and complete drained ones. Returns those that completed."""
    await db.execute(
        """UPDATE dm_campaigns SET status = 'cancelled', error = 'expired', completed_at = clock_timestamp()
           WHERE status IN ('requested', 'awaiting_confirmation', 'running', 'paused') AND expires_at <= NOW()"""
    )
    return await db.fetch(
        """UPDATE dm_campaigns c SET status = 'completed', error = NULL, completed_at = clock_timestamp()
           WHERE c.status = 'running' AND NOT EXISTS (
               SELECT 1 FROM dm_campaign_recipients r
               WHERE r.campaign_id = c.id AND r.status IN ('pending', 'sending'))
           RETURNING *"""
    )


async def next_campaigns() -> list[Any]:
    """Running campaigns, the one that waited longest first, so servers take turns."""
    return await db.fetch(
        """SELECT * FROM dm_campaigns WHERE status = 'running' AND expires_at > NOW()
           ORDER BY last_dispatch_at NULLS FIRST, id"""
    )


async def claim_channel_post(campaign) -> bool:
    """True once per campaign, for the caller that may post in the channel. Starts the server's cooldown."""
    async with db.transaction() as conn:
        if not _allowed(await _lock_switches(conn, campaign['guild_id']), campaign['audience']):
            return False
        return bool(
            await conn.fetchval(
                """UPDATE dm_campaigns SET post_claimed_at = clock_timestamp(),
                       first_dispatch_at = COALESCE(first_dispatch_at, clock_timestamp())
                   WHERE id = $1 AND status = 'running' AND post_channel_id IS NOT NULL AND post_claimed_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM dm_dispatch_state WHERE hold_reason IS NOT NULL)
                   RETURNING 1""",
                campaign['id'],
            )
        )


async def record_channel_post(campaign_id: int) -> None:
    await db.execute('UPDATE dm_campaigns SET posted_at = clock_timestamp() WHERE id = $1', campaign_id)


async def peek_recipient(campaign_id: int) -> int | None:
    return await db.fetchval(
        """SELECT user_id FROM dm_campaign_recipients WHERE campaign_id = $1 AND status = 'pending'
           ORDER BY ctid LIMIT 1""",
        campaign_id,
    )


async def skip_recipient(campaign_id: int, user_id: int, reason: str) -> None:
    await db.execute(
        """WITH dropped AS (
               UPDATE dm_campaign_recipients SET status = 'skipped', reason = $3
               WHERE campaign_id = $1 AND user_id = $2 AND status = 'pending' RETURNING campaign_id)
           UPDATE dm_campaigns c SET skipped = c.skipped + 1 FROM dropped d WHERE c.id = d.campaign_id""",
        campaign_id,
        user_id,
        reason,
    )


async def claim_recipient(campaign_id: int, user_id: int) -> Claim | None:
    """Reserve one DM and count it against every limit, in one transaction, before anything is sent.

    None means "not now": a limit is reached, sending is on hold, or the campaign or member changed.
    """
    async with db.transaction() as conn:
        # The member's lock first, always: a Stop being saved now is either seen below or waits for this claim.
        await _lock_member(conn, user_id)
        # Then one claim at a time across the bot, so the limits cannot be overshot.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('dm_dispatch', 0))")
        if await conn.fetchval('SELECT hold_reason FROM dm_dispatch_state WHERE id = 1'):
            return None
        about = await conn.fetchrow('SELECT guild_id, audience FROM dm_campaigns WHERE id = $1', campaign_id)
        if about is None or not _allowed(await _lock_switches(conn, about['guild_id']), about['audience']):
            return None
        campaign = await conn.fetchrow(
            """SELECT * FROM dm_campaigns
               WHERE id = $1 AND status = 'running' AND expires_at > clock_timestamp() FOR UPDATE""",
            campaign_id,
        )
        if campaign is None:
            return None
        used = await conn.fetchrow(
            """SELECT COUNT(*) AS day, MAX(attempted_at) > clock_timestamp() - make_interval(secs => $1) AS too_soon,
                      COUNT(*) FILTER (WHERE user_id = $2) AS person,
                      EXISTS (SELECT 1 FROM dm_campaign_recipients r WHERE r.user_id = $2 AND r.status = 'unreachable'
                                AND r.attempted_at > clock_timestamp() - $3::interval) AS closed
               FROM dm_dispatch_log WHERE attempted_at > clock_timestamp() - INTERVAL '24 hours'""",
            float(MIN_INTERVAL_SECONDS),
            user_id,
            CLOSED_DM_MEMORY,
        )
        if used['day'] >= DAILY_CAP or used['too_soon']:
            return None
        blocked = 'recently_messaged' if used['person'] else 'dms_closed' if used['closed'] else None
        if campaign['audience'] == 'inactive' and await conn.fetchval(
            """SELECT EXISTS (SELECT 1 FROM user_activity_daily
                              WHERE guild_id = $1 AND user_id = $2
                                AND activity_date > (NOW() AT TIME ZONE 'UTC')::date - $3::int)
                   OR EXISTS (SELECT 1 FROM users WHERE discord_id = $2::bigint::text AND NOT presence_opt_in)""",
            campaign['guild_id'],
            user_id,
            campaign['inactive_days'],
        ):
            blocked = 'not_eligible'
        if await conn.fetchval(_STOPPED_SQL, user_id, campaign['guild_id']):
            blocked = 'stopped'
        elif campaign['audience'] == 'former' and not blocked:
            # One message per departure, whatever happens to it, and only for the departure that was counted:
            # someone who came back and left again since then may have been kicked this time.
            taken = await conn.fetchval(
                """UPDATE dm_departures SET used_at = clock_timestamp()
                   WHERE guild_id = $1 AND user_id = $2 AND used_at IS NULL AND left_at > NOW() - $3::interval
                     AND left_at < LEAST($5::timestamptz, NOW() - $6::interval)
                     AND EXISTS (SELECT 1 FROM dm_campaign_recipients
                                 WHERE campaign_id = $4 AND user_id = $2 AND status = 'pending')
                   RETURNING 1""",
                campaign['guild_id'],
                user_id,
                FORMER_WINDOW,
                campaign_id,
                campaign['claimed_at'],
                DEPARTURE_SETTLE,
            )
            blocked = None if taken else 'not_eligible'
        claimed = await conn.fetchval(
            """UPDATE dm_campaign_recipients
               SET status = CASE WHEN $3::text IS NULL THEN 'sending' ELSE 'skipped' END, reason = $3::text,
                   attempted_at = CASE WHEN $3::text IS NULL THEN clock_timestamp() END
               WHERE campaign_id = $1 AND user_id = $2 AND status = 'pending' RETURNING 1""",
            campaign_id,
            user_id,
            blocked,
        )
        if not claimed:
            return None
        if blocked:
            await conn.execute('UPDATE dm_campaigns SET skipped = skipped + 1 WHERE id = $1', campaign_id)
            return None
        log_id = await conn.fetchval(
            'INSERT INTO dm_dispatch_log (user_id, guild_id) VALUES ($1, $2) RETURNING id',
            user_id,
            campaign['guild_id'],
        )
        await conn.execute(
            """UPDATE dm_campaigns SET last_dispatch_at = clock_timestamp(),
                   first_dispatch_at = COALESCE(first_dispatch_at, clock_timestamp())
               WHERE id = $1""",
            campaign_id,
        )
        return Claim(campaign, user_id, log_id)


async def finish_recipient(claim: Claim, status: str, reason: str | None = None, *, hold: str | None = None) -> None:
    """Record what happened to a claimed DM, and pause after repeated failures or many stops.

    ``hold`` also stops every campaign, in the same transaction: a crash cannot lose Discord's refusal.
    """
    async with db.transaction() as conn:
        if hold:
            await _hold_all(conn, hold)
        done = await conn.fetchval(
            """UPDATE dm_campaign_recipients SET status = $3, reason = $4
               WHERE campaign_id = $1 AND user_id = $2 AND status = 'sending' RETURNING 1""",
            claim.campaign['id'],
            claim.user_id,
            status,
            reason,
        )
        if not done:
            return
        await conn.execute(
            """UPDATE dm_campaigns SET
                   sent = sent + ($2::text = 'sent')::int,
                   failed = failed + ($2::text = 'failed')::int,
                   unreachable = unreachable + ($2::text = 'unreachable')::int,
                   skipped = skipped + ($2::text = 'skipped')::int,
                   consecutive_failures = CASE WHEN $2::text IN ('failed', 'unreachable')
                                               THEN consecutive_failures + 1
                                               WHEN $2::text = 'sent' THEN 0 ELSE consecutive_failures END,
                   error = CASE WHEN status = 'running' AND $2::text IN ('failed', 'unreachable')
                                     AND consecutive_failures + 1 >= $3 THEN 'too_many_failures' ELSE error END,
                   status = CASE WHEN status = 'running' AND $2::text IN ('failed', 'unreachable')
                                      AND consecutive_failures + 1 >= $3 THEN 'paused' ELSE status END
               WHERE id = $1""",
            claim.campaign['id'],
            status,
            MAX_CONSECUTIVE_FAILURES,
        )
        if status == 'sent':
            await _pause_if_many_stops(conn, claim.campaign['id'])


async def return_claim(claim: Claim) -> None:
    """Put a claimed recipient back when it is certain that nothing was sent.

    People who left are skipped instead: the claim used up the one message they can get after leaving.
    """
    former = claim.campaign['audience'] == 'former'
    async with db.transaction() as conn:
        returned = await conn.fetchval(
            """UPDATE dm_campaign_recipients
               SET status = CASE WHEN $3::boolean THEN 'skipped' ELSE 'pending' END,
                   reason = CASE WHEN $3::boolean THEN 'not_sent' END, attempted_at = NULL
               WHERE campaign_id = $1 AND user_id = $2 AND status = 'sending' RETURNING 1""",
            claim.campaign['id'],
            claim.user_id,
            former,
        )
        if not returned:
            return
        await conn.execute('DELETE FROM dm_dispatch_log WHERE id = $1', claim.log_id)
        if former:
            await conn.execute('UPDATE dm_campaigns SET skipped = skipped + 1 WHERE id = $1', claim.campaign['id'])


async def pause_with_error(campaign_id: int, error: str) -> None:
    await db.execute(
        "UPDATE dm_campaigns SET status = 'paused', error = $2 WHERE id = $1 AND status = 'running'", campaign_id, error
    )


async def _hold_all(conn, reason: str) -> None:
    """Stop every campaign after Discord pushed back. Only a bot operator can release it."""
    await conn.execute(
        """UPDATE dm_dispatch_state SET hold_reason = $1, held_at = clock_timestamp()
           WHERE id = 1 AND hold_reason IS NULL""",
        reason,
    )
    await conn.execute("UPDATE dm_campaigns SET status = 'paused', error = 'discord_hold' WHERE status = 'running'")


async def release_hold() -> str | None:
    """Lift the hold. Campaigns stay paused until their own admins resume them. Returns the old reason."""
    async with db.transaction() as conn:
        reason = await conn.fetchval('SELECT hold_reason FROM dm_dispatch_state WHERE id = 1 FOR UPDATE')
        await conn.execute('UPDATE dm_dispatch_state SET hold_reason = NULL, held_at = NULL WHERE id = 1')
    return reason
