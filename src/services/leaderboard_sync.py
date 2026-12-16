"""Replace VEKA's Discord board snapshots with bounded activity aggregates."""

from datetime import date, timedelta
from typing import TypedDict

from src.database.database import Database, db

METRICS = ('xp', 'messages', 'voice')
PERIODS = ('week', 'month', 'all')
BOARD_LIMIT = 100

# Global all-time uses canonical users totals (including activity before daily
# rollups existed). Periods and guild boards use the per-guild UTC rollups.
# Voice is stored in minutes locally but the cross-source contract uses seconds.
_BOARDS_SQL = """
WITH daily AS (
    SELECT d.user_id::text AS provider_user_id, p.period,
           SUM(d.xp_earned) AS xp, SUM(d.messages) AS messages,
           SUM(d.voice_minutes)::numeric * 60 AS voice
    FROM user_activity_daily d
    CROSS JOIN LATERAL (VALUES
        ('week', d.activity_date >= $2),
        ('month', d.activity_date >= $3),
        ('all', $1::bigint IS NOT NULL)
    ) p(period, included)
    WHERE ($1 IS NULL OR d.guild_id = $1) AND ($1 IS NOT NULL OR d.activity_date >= $3)
      AND d.user_id > 0 AND p.included
    GROUP BY d.user_id, p.period
), totals AS (
    SELECT * FROM daily
    UNION ALL
    SELECT discord_id, 'all', points, total_messages, total_voice_minutes::numeric * 60
    FROM users
    WHERE $1 IS NULL AND discord_id ~ '^[1-9][0-9]{0,19}$'
      AND (length(discord_id) < 20 OR discord_id COLLATE "C" <= '18446744073709551615')
), ranked AS (
    SELECT provider_user_id, period, metric, value,
           row_number() OVER (PARTITION BY period, metric ORDER BY value DESC, provider_user_id) AS rank
    FROM totals
    CROSS JOIN LATERAL (VALUES ('xp', xp), ('messages', messages), ('voice', voice)) m(metric, value)
    WHERE value BETWEEN 1 AND 9223372036854775807
)
SELECT provider_user_id, period, metric, value::bigint
FROM ranked WHERE rank <= $4 ORDER BY period, metric, rank
"""


class BoardEntry(TypedDict):
    provider_user_id: str
    value: int


async def read_boards(
    guild_id: int | None, today: date, database: Database = db
) -> dict[tuple[str, str], list[BoardEntry]]:
    boards: dict[tuple[str, str], list[BoardEntry]] = {(m, p): [] for m in METRICS for p in PERIODS}
    rows = await database.fetch(
        _BOARDS_SQL, guild_id, today - timedelta(days=6), today - timedelta(days=29), BOARD_LIMIT
    )
    for row in rows:
        boards[row['metric'], row['period']].append(
            {'provider_user_id': row['provider_user_id'], 'value': row['value']}
        )
    return boards
