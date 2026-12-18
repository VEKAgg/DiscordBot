"""Offline regressions for the member-facing XP and activity readouts."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from src.cogs.rpg import rpg_manager
from src.utils.card_generator import generate_rank_card
from src.utils.level_progress import LevelProgress


@pytest.mark.parametrize(
    ('xp', 'level', 'earned', 'span', 'remaining', 'filled'),
    [
        (-50, 0, 0, 100, 100, 0),
        (0, 0, 0, 100, 100, 0),
        (99, 0, 99, 100, 1, 11),
        (100, 1, 0, 300, 300, 0),
        (250, 1, 150, 300, 150, 6),
        (399, 1, 299, 300, 1, 11),
        (400, 2, 0, 500, 500, 0),
        (1_000_000 - 1, 99, 19_899, 19_900, 1, 11),
        (1_000_000, 100, 0, 20_100, 20_100, 0),
    ],
)
def test_level_progress_boundaries(xp, level, earned, span, remaining, filled):
    progress = LevelProgress(xp)
    assert progress.total_xp == max(0, xp)
    assert (progress.level, progress.earned, progress.span, progress.remaining, progress.filled(12)) == (
        level,
        earned,
        span,
        remaining,
        filled,
    )


@pytest.mark.parametrize(('days_ago', 'expected'), [(None, 0), (0, 30), (1, 30), (2, 0)])
def test_streak_read_respects_utc_expiry(days_ago, expected):
    today = datetime.now(UTC).date()
    row = {'current_streak': 30, 'last_streak_date': today - timedelta(days=days_ago) if days_ago is not None else None}
    assert rpg_manager._current_streak(row, today) == expected


async def test_png_bar_restarts_at_threshold_and_fills_within_level():
    async def bar_pixel(xp, x):
        with Image.open(await generate_rank_card('TestUser', None, LevelProgress(xp), 1, 0)) as card:
            return card.getpixel((x, 191))

    assert await bar_pixel(400, 240) == (26, 26, 46)  # no fill even with 400 XP overall
    assert await bar_pixel(650, 500) == (255, 107, 0)  # halfway through level 2
    assert await bar_pixel(650, 580) == (26, 26, 46)


async def test_level_rank_and_stats_agree_on_progress(monkeypatch, mock_bot, mock_db, mock_interaction):
    rpg_manager.runtime_state.db_available = True
    mock_db.fetch_one.return_value = {
        'points': 400,
        'rank': 2,
        'current_streak': 30,
        'last_streak_date': datetime.now(UTC).date() - timedelta(days=2),
        'longest_streak': 30,
        'presence_opt_in': False,
        'total_messages': 9,
        'total_voice_minutes': 10,
        'total_commands': 3,
    }
    monkeypatch.setattr(rpg_manager, 'db', mock_db)
    monkeypatch.setattr('src.utils.footer.build_footer', AsyncMock(return_value=''))
    session = MagicMock()
    session.get.side_effect = OSError('offline')
    monkeypatch.setattr(rpg_manager, 'get_session', lambda: session)
    cog = rpg_manager.RPGManager(mock_bot)
    response = mock_interaction.response.send_message

    await cog.level_command.callback(cog, mock_interaction, user=None)
    level = response.await_args.kwargs['embed'].description
    assert 'Across all servers' in level and '#2' in level
    assert 'Level 2' in level and '400 total XP' in level
    assert '0 / 500 XP toward level 3' in level and '500 XP to go' in level

    await cog.activity_stats_command.callback(cog, mock_interaction, user=None)
    stats = response.await_args.kwargs['embed']
    assert '0 / 500 XP toward level 3' in stats.description and '500 XP to go' in stats.description
    assert 'Active Member' not in stats.description
    assert '0d (Best: 30d)' in stats.description and 'Streak multiplier: 1×' in stats.description
    assert not any(field.name.endswith('Gaming') for field in stats.fields)

    mock_interaction.response.defer = AsyncMock()
    mock_interaction.response.is_done.return_value = True
    await cog.rank_command.callback(cog, mock_interaction, user=None)
    card = mock_interaction.followup.send.await_args.kwargs['file']
    assert 'Across all servers: Rank #2' in card.description
    assert '0 / 500 XP toward level 3; 500 XP to go' in card.description
    assert 'Current streak: 0d' in card.description


async def test_missing_user_starts_at_zero_without_rank(monkeypatch, mock_bot, mock_db, mock_interaction):
    rpg_manager.runtime_state.db_available = True
    monkeypatch.setattr(rpg_manager, 'db', mock_db)
    cog = rpg_manager.RPGManager(mock_bot)
    monkeypatch.setattr('src.utils.footer.build_footer', AsyncMock(return_value=''))
    await cog.level_command.callback(cog, mock_interaction, user=None)
    level = mock_interaction.response.send_message.await_args.kwargs['embed'].description
    assert 'Unranked' in level and 'Level 0' in level and '0 / 100 XP toward level 1' in level
