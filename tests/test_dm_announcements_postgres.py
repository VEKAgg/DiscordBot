"""DM announcement rules against a real PostgreSQL: who is reached, how often, and what stops it."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import nextcord
import pytest
import pytest_asyncio

from src.cogs.admin import dm_announcements as cog_module
from src.services import dm_announcements as service
from src.services.dm_announcements import CampaignError
from src.utils.outbound import SendOutcome, SendStatus
from tests.test_schema_postgres import migrated_db  # noqa: F401 -- shared fixture

pytestmark = [
    pytest.mark.skipif(not os.getenv('VEKA_TEST_DATABASE_URL'), reason='VEKA_TEST_DATABASE_URL not set'),
    pytest.mark.asyncio(loop_scope='module'),
]

GUILD = 7100
ADMIN = 1
TABLES = 'dm_preferences, dm_departures, dm_campaigns, dm_campaign_recipients, dm_dispatch_log'


@pytest_asyncio.fixture(loop_scope='module')
async def pg(migrated_db, monkeypatch):  # noqa: F811 -- pytest resolves the imported fixture
    monkeypatch.setattr(service, 'db', migrated_db)
    monkeypatch.setattr(cog_module, 'db', migrated_db)
    monkeypatch.setattr(service, 'MIN_INTERVAL_SECONDS', 0)
    await migrated_db.execute(f'TRUNCATE {TABLES}, guild_modules')
    await migrated_db.execute('UPDATE dm_dispatch_state SET hold_reason = NULL')
    return migrated_db


async def create(pg, audience='members', guild=GUILD, **fields):
    async with pg.transaction() as conn:
        return await service.create_campaign(
            conn, guild_id=guild, actor_id=ADMIN, source='discord', audience=audience, title='T', body='B', **fields
        )


async def running(pg, users, audience='members', guild=GUILD, **fields):
    row = await create(pg, audience, guild, **fields)
    row = await service.store_preview(await service.claim_preview(row['id']), len(users), users)
    async with pg.transaction() as conn:
        return await service.confirm_campaign(conn, guild, row['id'], ADMIN, len(users))


async def stop(pg, user, guild=GUILD, stopped=True):
    async with pg.transaction() as conn:
        await service.set_stopped(conn, user, guild, stopped)


async def claimed(campaign_id, user) -> service.Claim:
    claim = await service.claim_recipient(campaign_id, user)
    assert claim is not None
    return claim


async def leave(pg, user, guild=GUILD, joined=None, settled=True):
    await service.member_left(guild, user, joined or datetime(2026, 1, 1, tzinfo=UTC))
    if settled:  # past the wait for a late kick or ban report
        await pg.execute("UPDATE dm_departures SET left_at = left_at - INTERVAL '11 minutes' WHERE user_id = $1", user)


async def refusal(awaitable) -> str:
    with pytest.raises(CampaignError) as caught:
        await awaitable
    return caught.value.code


async def test_members_are_on_by_default_and_every_kind_of_stop_wins(pg):
    await stop(pg, 11)
    await stop(pg, 12, service.EVERYWHERE)
    await stop(pg, 13, guild=999)  # another server's stop does not count here
    assert set(await service.without_refusals(GUILD, [10, 11, 12, 13])) == {10, 13}
    await stop(pg, 12, GUILD, stopped=False)  # choosing one server again beats "every server"
    assert set(await service.without_refusals(GUILD, [11, 12])) == {12}
    await stop(pg, 12, service.EVERYWHERE)  # and a later "every server" beats that
    assert await service.without_refusals(GUILD, [11, 12]) == []


async def test_stop_after_confirmation_removes_the_queued_message(pg):
    campaign = await running(pg, [21, 22])
    await stop(pg, 21)
    assert await service.claim_recipient(campaign['id'], 21) is None
    assert await service.peek_recipient(campaign['id']) == 22
    row = await service.get_campaign(GUILD, campaign['id'])
    assert (row['skipped'], row['sent']) == (1, 0)
    assert (await service.claim_recipient(campaign['id'], 22)).user_id == 22


async def test_nobody_is_claimed_twice_even_concurrently(pg):
    campaign = await running(pg, [31])
    claims = await asyncio.gather(*(service.claim_recipient(campaign['id'], 31) for _ in range(5)))
    assert sum(c is not None for c in claims) == 1
    await service.recover_interrupted()  # still being sent: left alone
    assert (await service.get_campaign(GUILD, campaign['id']))['failed'] == 0
    await pg.execute("UPDATE dm_campaign_recipients SET attempted_at = NOW() - INTERVAL '11 minutes'")
    await service.recover_interrupted()  # crash while sending: never sent again
    assert await service.peek_recipient(campaign['id']) is None
    assert (await service.get_campaign(GUILD, campaign['id']))['failed'] == 1


async def test_limits_hold_across_servers(pg, monkeypatch):
    first = await running(pg, [41, 42, 43])
    second = await running(pg, [41, 44], guild=GUILD + 1)
    monkeypatch.setattr(service, 'DAILY_CAP', 2)
    assert await service.claim_recipient(first['id'], 41)
    assert await service.claim_recipient(second['id'], 41) is None  # one per person per day, any server
    assert await service.claim_recipient(first['id'], 42)
    assert await service.claim_recipient(second['id'], 44) is None  # daily cap
    monkeypatch.setattr(service, 'DAILY_CAP', 100)
    monkeypatch.setattr(service, 'MIN_INTERVAL_SECONDS', 20)
    assert await service.claim_recipient(first['id'], 43) is None  # too soon
    assert await service.peek_recipient(first['id']) == 43  # still queued for later


async def test_one_campaign_at_a_time_then_cooldown(pg, monkeypatch):
    campaign = await running(pg, [51])
    assert await refusal(create(pg)) == 'job_in_progress'
    claim = await claimed(campaign['id'], 51)
    await service.finish_recipient(claim, 'sent')
    assert [c['id'] for c in await service.finish_campaigns()] == [campaign['id']]
    assert await refusal(create(pg)) == 'cooldown'
    monkeypatch.setattr(service, 'MIN_INTERVAL_SECONDS', 20)
    summary = await service.summary(GUILD)
    assert summary['next_allowed_at'] and summary['limits']['per_day'] == service.DAILY_CAP


async def test_confirm_needs_the_author_and_the_exact_count(pg):
    row = await create(pg)
    await service.store_preview(await service.claim_preview(row['id']), 2, [61, 62])

    async def confirm(actor, count, guild=GUILD):
        async with pg.transaction() as conn:
            return await service.confirm_campaign(conn, guild, row['id'], actor, count)

    assert await refusal(confirm(99, 2)) == 'not_requester'
    assert await refusal(confirm(ADMIN, 3)) == 'count_changed'
    assert await refusal(confirm(ADMIN, 2, guild=GUILD + 1)) == 'not_found'
    assert (await confirm(ADMIN, 2))['status'] == 'running'
    assert await refusal(confirm(ADMIN, 2)) == 'bad_status'


async def test_people_who_left_get_one_message_unless_they_stopped_or_were_removed(pg):
    await stop(pg, 71)
    await stop(pg, 72, service.EVERYWHERE)
    for user in (70, 71, 72, 73, 74, 75):
        await leave(pg, user)
    await service.member_removed(GUILD, 73, remember=True)  # kicked or banned
    await service.member_joined(GUILD, 74)  # already back
    await stop(pg, 75, service.EVERYWHERE)  # stopped after leaving
    await leave(pg, 76, settled=False)  # may still turn out to be a kick
    assert await service.former_candidates(GUILD) == [70]
    stored = {r['user_id'] for r in await pg.fetch('SELECT user_id FROM dm_departures')}
    assert stored == {70, 73, 76}  # nobody who stopped or came back
    campaign = await running(pg, [70], 'former')
    assert await service.claim_recipient(campaign['id'], 70)
    assert await service.former_candidates(GUILD) == []  # used up, even if the send then fails


async def test_a_departure_starts_over_only_after_joining_again(pg):
    await leave(pg, 77)
    async with pg.transaction() as conn:
        assert len(await service.take_left_list(conn, GUILD, ADMIN, [77], lambda: True)) == 1
    await leave(pg, 77)  # the same departure reported twice
    assert await service.former_candidates(GUILD) == []
    await leave(pg, 77, joined=datetime.now(UTC) + timedelta(seconds=1))  # joined again, then left again
    assert await service.former_candidates(GUILD) == [77]


async def test_kicks_and_bans_are_not_remembered_whichever_event_comes_first(pg, monkeypatch):
    enabled = AsyncMock(return_value=True)
    monkeypatch.setattr(cog_module.guild_modules_service, 'enabled', enabled)
    monkeypatch.setattr(cog_module.runtime_state, 'db_available', True)
    monkeypatch.setattr(service, 'DEPARTURE_SETTLE', timedelta(0))
    cog = cog_module.DMAnnouncements(MagicMock())
    guild = MagicMock(id=GUILD)
    guild.get_member.return_value = None  # as in production: the member is gone before the entry arrives

    def member(user_id, bot=False, pending=False):
        joined = datetime(2026, 1, 1, tzinfo=UTC)
        return MagicMock(id=user_id, guild=guild, bot=bot, pending=pending, joined_at=joined)

    def kick(user_id):  # the real nextcord entry, not a stand-in
        data = {'id': '1', 'user_id': '5', 'target_id': str(user_id), 'action_type': 20}
        return nextcord.AuditLogEntry(auto_moderation_rules={}, users={}, data=data, guild=guild)  # type: ignore

    assert kick(181).target is None
    await cog.on_member_remove(member(181))
    await cog.on_guild_audit_log_entry_create(kick(181))
    await cog.on_guild_audit_log_entry_create(kick(187))
    await cog.on_member_remove(member(187))
    await cog.on_member_ban(guild, MagicMock(id=182))
    await cog.on_member_remove(member(182))
    await cog.on_member_remove(member(183, bot=True))
    await cog.on_member_remove(member(184, pending=True))
    await cog.on_member_remove(member(185))
    enabled.return_value = False  # feature off: nobody is remembered
    await cog.on_member_remove(member(186))
    enabled.return_value = True
    guild.me.guild_permissions.view_audit_log = False  # could not tell a kick apart
    await cog.on_member_remove(member(188))
    assert await service.former_candidates(GUILD) == [185]
    assert await pg.fetchval('SELECT COUNT(*) FROM dm_departures WHERE user_id IN (183, 184, 186, 188)') == 0


async def test_failures_and_stops_pause_the_campaign(pg):
    users = list(range(800, 805))
    campaign = await running(pg, users)
    for user in users:
        await service.finish_recipient(await claimed(campaign['id'], user), 'unreachable')
    row = await service.get_campaign(GUILD, campaign['id'])
    assert (row['status'], row['error']) == ('paused', 'too_many_failures')

    users = list(range(900, 921))
    campaign = await running(pg, users, guild=GUILD + 1)
    for user in users[:20]:
        await service.finish_recipient(await claimed(campaign['id'], user), 'sent')
    for user in (900, 900, 901):  # pressing twice counts once
        async with pg.transaction() as conn:
            await service.record_stop_after(conn, campaign['id'], user)
    row = await service.get_campaign(GUILD + 1, campaign['id'])
    assert (row['status'], row['error'], row['stops']) == ('paused', 'many_stops', 2)


async def test_hold_stops_every_server_until_released(pg):
    first, second = await running(pg, [91]), await running(pg, [92], guild=GUILD + 1)
    claim = await claimed(first['id'], 91)
    await service.finish_recipient(claim, 'failed', 'discord_refused', hold='discord_refused')
    assert await service.next_campaigns() == []
    assert await service.claim_recipient(second['id'], 92) is None

    async def resume():
        async with pg.transaction() as conn:
            return await service.resume_campaign(conn, GUILD + 1, second['id'])

    assert await refusal(resume()) == 'discord_hold'
    assert await service.release_hold() == 'discord_refused'
    assert (await resume())['status'] == 'running'


@pytest.mark.parametrize(
    ('outcome', 'recipient', 'campaign_status', 'held'),
    [
        (SendOutcome(SendStatus.SENT), 'sent', 'running', False),
        (SendOutcome(SendStatus.FORBIDDEN, error='50007'), 'unreachable', 'running', False),
        (SendOutcome(SendStatus.FORBIDDEN, error='50278'), 'unreachable', 'running', False),
        (SendOutcome(SendStatus.FAILED, error='500/0'), 'failed', 'running', False),
        (SendOutcome(SendStatus.FAILED, error='TimeoutError'), 'failed', 'running', False),
        (SendOutcome(SendStatus.DROPPED_BUDGET), 'pending', 'running', False),
        (SendOutcome(SendStatus.FORBIDDEN, error='20026'), 'failed', 'paused', True),
        (SendOutcome(SendStatus.FAILED, error='400/40003'), 'failed', 'paused', True),
        (SendOutcome(SendStatus.FAILED, error='429/0'), 'failed', 'paused', True),
    ],
)
async def test_sender_maps_every_discord_answer(pg, monkeypatch, outcome, recipient, campaign_status, held):
    member = MagicMock(id=101, bot=False, pending=False, roles=[])
    guild = MagicMock(id=GUILD, unavailable=False, icon=None, chunked=True)
    guild.name = 'Server'
    guild.get_member = {101: member}.get
    bot = MagicMock(guilds=[guild], notifier=None)
    bot.get_guild.return_value = guild
    dm = AsyncMock(return_value=outcome)
    monkeypatch.setattr(
        cog_module, 'outbound', SimpleNamespace(dm=dm, snapshot=lambda: {'dm_breaker_open': False}, send=AsyncMock())
    )
    monkeypatch.setattr(cog_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    cog = cog_module.DMAnnouncements(bot)

    campaign = await running(pg, [100, 101])  # 100 left the server after the preview
    assert await cog._advance(campaign)
    dm.assert_awaited_once()
    rows = {r['user_id']: r for r in await pg.fetch('SELECT * FROM dm_campaign_recipients')}
    assert (rows[100]['status'], rows[100]['reason']) == ('skipped', 'left_server')
    assert rows[101]['status'] == recipient
    assert (await service.get_campaign(GUILD, campaign['id']))['status'] == campaign_status
    assert bool(await pg.fetchval('SELECT hold_reason FROM dm_dispatch_state')) is held
    buttons = [item.custom_id for item in dm.await_args.kwargs['view'].children]
    assert buttons == [f'dmann:stop:{GUILD}:{campaign["id"]}', f'dmann:stopall:{GUILD}:{campaign["id"]}']


async def test_stop_button_from_a_dm_is_saved_and_counted(pg):
    campaign = await running(pg, [111])
    await service.finish_recipient(await claimed(campaign['id'], 111), 'sent')
    bot = MagicMock()
    bot.get_guild.return_value = None  # still works after the bot left the server
    interaction = MagicMock(data={'custom_id': f'dmann:stop:{GUILD}:{campaign["id"]}'}, user=SimpleNamespace(id=111))
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    await cog_module.DMAnnouncements(bot).on_interaction(interaction)
    assert 'Done' in interaction.followup.send.await_args.args[0]
    assert await service.is_stopped(111, GUILD)
    assert (await service.get_campaign(GUILD, campaign['id']))['stops'] == 1


async def test_stop_racing_a_claim_is_never_lost(pg):
    """A Stop saved at the moment of a claim either prevents that DM or is saved right after it. No deadlock."""
    users = list(range(1200, 1230))
    campaign = await running(pg, users)
    for user in users:
        claim, _ = await asyncio.wait_for(
            asyncio.gather(service.claim_recipient(campaign['id'], user), stop(pg, user)), timeout=10
        )
        assert await service.is_stopped(user, GUILD)
        assert await service.claim_recipient(campaign['id'], user) is None
        if claim:
            await service.finish_recipient(claim, 'sent')


async def test_unsent_claim_goes_back_but_never_allows_a_second_message_after_leaving(pg):
    campaign = await running(pg, [121])
    await service.return_claim(await claimed(campaign['id'], 121))
    assert await pg.fetchval('SELECT COUNT(*) FROM dm_dispatch_log') == 0
    assert await service.claim_recipient(campaign['id'], 121)

    await leave(pg, 122, GUILD + 1)
    former = await running(pg, [122], 'former', guild=GUILD + 1)
    claim = await claimed(former['id'], 122)
    await stop(pg, 122, GUILD + 1)
    await stop(pg, 122, GUILD + 1, stopped=False)
    await service.return_claim(claim)
    assert await service.claim_recipient(former['id'], 122) is None
    assert await service.former_candidates(GUILD + 1) == []
    assert await pg.fetchval('SELECT COUNT(*) FROM dm_dispatch_log WHERE user_id = 122') == 0  # nothing was sent


async def test_early_stops_count_once_enough_were_sent_and_resume_accepts_them(pg):
    users = list(range(1300, 1325))
    campaign = await running(pg, users)
    for index, user in enumerate(users[:20]):
        await service.finish_recipient(await claimed(campaign['id'], user), 'sent')
        if index < 2:
            async with pg.transaction() as conn:
                await service.record_stop_after(conn, campaign['id'], user)
    assert (await service.get_campaign(GUILD, campaign['id']))['error'] == 'many_stops'
    async with pg.transaction() as conn:
        await service.resume_campaign(conn, GUILD, campaign['id'])
    await service.finish_recipient(await claimed(campaign['id'], users[20]), 'sent')
    assert (await service.get_campaign(GUILD, campaign['id']))['status'] == 'running'


async def test_frozen_lists_are_rechecked_for_closed_dms_activity_and_the_module(pg):
    first, second = await running(pg, [131]), await running(pg, [131, 132], guild=GUILD + 1)
    await service.finish_recipient(await claimed(first['id'], 131), 'unreachable')
    await pg.execute("UPDATE dm_dispatch_log SET attempted_at = NOW() - INTERVAL '25 hours'")
    assert await service.claim_recipient(second['id'], 131) is None  # closed DMs, learned from another server

    await pg.execute("UPDATE guild_modules SET disabled = ARRAY['dm_announcements'] WHERE guild_id = $1", GUILD + 1)
    assert await service.claim_recipient(second['id'], 132) is None
    assert await service.peek_recipient(second['id']) == 132  # waits, not lost

    quiet, opted_out, active = 1000000000000000001, 1000000000000000002, 1000000000000000003  # 19 digits
    await pg.execute(
        'INSERT INTO users (discord_id, presence_opt_in) VALUES ($1, FALSE) ON CONFLICT DO NOTHING', str(opted_out)
    )
    await pg.execute(
        'INSERT INTO user_activity_daily (user_id, guild_id) VALUES ($1, $2) ON CONFLICT DO NOTHING', active, GUILD + 2
    )
    people = [quiet, opted_out, active]
    assert await service.recently_active(GUILD + 2, 30, people) == {opted_out, active}
    third = await running(pg, people, 'inactive', guild=GUILD + 2, inactive_days=30)
    assert await service.claim_recipient(third['id'], opted_out) is None
    assert await service.claim_recipient(third['id'], active) is None
    await pg.execute("UPDATE guild_modules SET disabled = ARRAY['activity'] WHERE guild_id = $1", GUILD + 2)
    assert await service.claim_recipient(third['id'], quiet) is None  # activity is off: nobody can be called quiet
    await pg.execute("UPDATE guild_modules SET disabled = '{}'")
    assert await service.claim_recipient(third['id'], quiet)


async def test_a_late_preview_failure_does_not_touch_a_newer_claim(pg):
    row = await create(pg)
    old = await service.claim_preview(row['id'])
    await pg.execute("UPDATE dm_campaigns SET claimed_at = NOW() - INTERVAL '3 minutes'")
    new = await service.claim_preview(row['id'])
    await service.fail_preview(old, 'preview_failed')
    assert (await service.store_preview(new, 1, [141]))['status'] == 'awaiting_confirmation'


async def test_command_shows_the_message_then_sends_only_after_the_author_confirms(pg, monkeypatch, mock_interaction):
    def person(user_id, **extra):
        permissions = SimpleNamespace(administrator=user_id == ADMIN)
        fields = {'bot': False, 'pending': False, 'roles': [], 'guild_permissions': permissions} | extra
        return SimpleNamespace(id=user_id, **fields)

    people = {
        p.id: p for p in (person(ADMIN), person(151), person(152), person(153, bot=True), person(154, pending=True))
    }
    guild = MagicMock(id=GUILD, unavailable=False, icon=None, chunked=True, owner_id=5, members=list(people.values()))
    guild.name = 'Server'
    guild.get_member = people.get
    bot = MagicMock(guilds=[guild], notifier=None)
    bot.get_guild.return_value = guild
    dm = AsyncMock(return_value=SendOutcome(SendStatus.SENT))
    monkeypatch.setattr(
        cog_module, 'outbound', SimpleNamespace(dm=dm, snapshot=lambda: {'dm_breaker_open': False}, send=AsyncMock())
    )
    monkeypatch.setattr(cog_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    cog = cog_module.DMAnnouncements(bot)
    monkeypatch.setattr(cog_module.runtime_state, 'db_available', True)
    await stop(pg, 152)

    mock_interaction.user = SimpleNamespace(id=ADMIN)
    mock_interaction.guild = guild
    await cog.start(mock_interaction, audience='members', title='News', body='Hello', link_url='https://veka.gg')
    shown = mock_interaction.followup.send.await_args.kwargs
    assert shown['ephemeral'] and '**2** of 3' in shown['content']  # admin and 151; not stopped, bot or pending
    assert shown['embed'].title == 'News' and shown['view'].children[0].label == 'Send to 2'
    await cog.dispatch.coro(cog)
    dm.assert_not_awaited()  # nothing goes out before the confirmation

    stranger = AsyncMock(user=SimpleNamespace(id=151), guild=guild)
    assert await shown['view'].interaction_check(stranger) is False
    people[ADMIN].guild_permissions.administrator = False  # lost the role since writing it
    assert await shown['view'].interaction_check(mock_interaction) is False
    people[ADMIN].guild_permissions.administrator = True
    assert await shown['view'].interaction_check(mock_interaction) is True

    mock_interaction.response.edit_message = AsyncMock()
    await shown['view']._apply(mock_interaction, 'confirmed', 'ok')
    for _ in range(3):
        cog._next_dm_at = 0.0
        await cog.dispatch.coro(cog)
    assert sorted(call.args[0].id for call in dm.await_args_list) == [ADMIN, 151]
    await cog.dispatch.coro(cog)
    assert [c['sent'] for c in await service.finish_campaigns()] == [2]
    actions = [r['action'] for r in await pg.fetch('SELECT action FROM audit_logs WHERE guild_id = $1', str(GUILD))]
    assert {'dm_announcement_created', 'dm_announcement_confirmed'} <= set(actions)


async def test_a_server_whose_member_list_never_loads_does_not_block_others(pg, monkeypatch):
    async def never():
        await asyncio.Event().wait()

    def server(guild_id, chunked):
        guild = MagicMock(id=guild_id, unavailable=False, icon=None, chunked=chunked, chunk=never)
        guild.name = 'Server'
        guild.get_member = lambda uid: MagicMock(id=uid, bot=False, pending=False, roles=[]) if chunked else None
        guild.get_channel.return_value = MagicMock(spec=nextcord.TextChannel)
        return guild

    guilds = {GUILD: server(GUILD, False), GUILD + 1: server(GUILD + 1, True)}
    bot = MagicMock(guilds=list(guilds.values()), notifier=None, get_guild=guilds.get)
    dm, send = (
        AsyncMock(return_value=SendOutcome(SendStatus.SENT)),
        AsyncMock(return_value=SendOutcome(SendStatus.FORBIDDEN)),
    )
    monkeypatch.setattr(
        cog_module, 'outbound', SimpleNamespace(dm=dm, snapshot=lambda: {'dm_breaker_open': False}, send=send)
    )
    monkeypatch.setattr(cog_module.guild_modules_service, 'enabled', AsyncMock(return_value=True))
    monkeypatch.setattr(cog_module.runtime_state, 'db_available', True)
    monkeypatch.setattr(cog_module, 'MEMBER_LIST_TIMEOUT', 0.05)
    stalled = await running(pg, [161])
    healthy = await running(pg, [162], guild=GUILD + 1, post_channel_id=5)
    await cog_module.DMAnnouncements(bot).dispatch.coro(cog_module.DMAnnouncements(bot))
    assert await service.peek_recipient(stalled['id']) == 161  # not mistaken for someone who left
    row = await service.get_campaign(GUILD + 1, healthy['id'])
    assert row['sent'] == 1
    send.assert_awaited_once()
    assert row['post_claimed_at'] and row['posted_at'] is None  # the refused channel post is not reported as posted


async def test_confirming_from_discord_and_the_dashboard_at_once_does_not_deadlock(pg):
    from src.api.routes.modules import require_enabled

    for guild in range(GUILD + 100, GUILD + 120):  # no guild_modules row yet: the first writer inserts it
        row = await create(pg, guild=guild)
        await service.store_preview(await service.claim_preview(row['id']), 1, [171])
        ready = asyncio.Barrier(2)

        async def confirm(dashboard, guild=guild, campaign_id=row['id'], ready=ready):
            async with pg.transaction() as conn:
                await ready.wait()
                if dashboard:
                    await require_enabled(conn, guild, 'dm_announcements')
                    await asyncio.sleep(0.005)
                return await service.confirm_campaign(conn, guild, campaign_id, ADMIN, 1)

        results = await asyncio.wait_for(asyncio.gather(confirm(True), confirm(False), return_exceptions=True), 10)
        assert sorted(type(r).__name__ for r in results) == ['CampaignError', 'Record']  # one wins, one is told


async def test_left_list_is_private_small_and_shows_each_person_once(pg, monkeypatch, mock_interaction):
    await pg.execute("DELETE FROM audit_logs WHERE action = 'dm_left_list_shown'")
    for user in range(200, 220):
        await leave(pg, user)
    await stop(pg, 200)
    await service.member_removed(GUILD, 201, remember=True)
    admin = MagicMock(id=ADMIN)
    guild = MagicMock(id=GUILD, unavailable=False, chunked=True, owner_id=5)
    guild.get_member = {ADMIN: admin}.get
    other = MagicMock(id=GUILD + 1)
    other.get_member = lambda uid: MagicMock() if uid == 202 else None  # the bot can message this one itself
    bot = MagicMock(guilds=[guild, other], fetch_user=AsyncMock(return_value='some_name'))
    bot.get_guild.return_value = guild
    cog = cog_module.DMAnnouncements(bot)
    mock_interaction.guild = guild
    mock_interaction.user = SimpleNamespace(id=ADMIN)
    replies: list = []

    async def reply(_target, *_args, **kwargs):
        assert kwargs['ephemeral'] is True
        replies.append(kwargs['embed'].description)

    def listed():
        return {user for user in range(200, 220) if f'`{user}`' in replies[-1]}

    monkeypatch.setattr(cog_module, 'safe_send', reply)

    async def loses_admin(_user_id):
        admin.guild_permissions.administrator = False
        return 'some_name'

    bot.fetch_user = loses_admin  # while the names load
    await cog._left_list(mock_interaction)
    assert not listed() and await service.left_list_remaining(GUILD) == service.LEFT_LIST_PER_DAY
    admin.guild_permissions.administrator = True

    async def someone_stops(user_id):
        if user_id == 219:
            await stop(pg, 219)
        return 'some_name'

    bot.fetch_user = someone_stops
    await cog._left_list(mock_interaction)
    shown = listed()
    assert len(shown) == service.LEFT_LIST_PER_DAY - 1 and not shown & {200, 201, 202, 219}
    assert not shown & set(await service.former_candidates(GUILD))  # the bot will not message them as well

    await cog._left_list(mock_interaction)
    assert len(listed()) == 1 and not listed() & shown  # the rest of today's ten
    await cog._left_list(mock_interaction)
    assert 'Try again tomorrow' in replies[-1]

    await pg.execute("DELETE FROM audit_logs WHERE action = 'dm_left_list_shown'")
    await pg.execute("UPDATE guild_modules SET disabled = ARRAY['dm_announcements'] WHERE guild_id = $1", GUILD)
    await cog._left_list(mock_interaction)
    assert 'turned off' in replies[-1]


async def test_an_old_campaign_never_reaches_a_newer_departure(pg):
    await leave(pg, 78)
    campaign = await running(pg, [78], 'former')
    await service.member_joined(GUILD, 78)
    await leave(pg, 78, joined=datetime.now(UTC), settled=False)  # perhaps a kick, not reported yet
    assert await service.claim_recipient(campaign['id'], 78) is None
    assert await pg.fetchval('SELECT used_at FROM dm_departures WHERE user_id = 78') is None  # still theirs for later


async def test_list_rechecks_the_administrator_after_waiting_for_a_lock(pg):
    await leave(pg, 79)
    allowed = {'value': True}

    async def take():
        async with pg.transaction() as conn:
            return await service.take_left_list(conn, GUILD, ADMIN, [79], lambda: allowed['value'])

    async with pg.transaction() as conn:
        await service._lock_member(conn, 79)
        task = asyncio.create_task(take())
        await asyncio.sleep(0.1)
        assert not task.done()
        allowed['value'] = False
    assert await refusal(task) == 'changed'
    assert await service.former_candidates(GUILD) == [79]  # not used up


async def test_a_removal_stores_nobody_who_stopped_or_where_leaving_is_not_stored(pg):
    await stop(pg, 80)
    await service.member_removed(GUILD, 80, remember=True)
    await service.member_removed(GUILD, 81, remember=False)
    assert await pg.fetchval('SELECT COUNT(*) FROM dm_departures') == 0
    await leave(pg, 82)
    await service.member_removed(GUILD, 82, remember=False)
    assert await service.former_candidates(GUILD) == []
