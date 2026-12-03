"""Integration tests for multi-guild deduplication, multi-activity tracking, and lifecycle invalidation."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import fakeredis.aioredis
import pytest
from sqlalchemy import select

import app.bot.main as bot_main
from app.bot import session_lock
from app.bot.presence_tracker import (
    UserPresenceState,
    get_presence_state,
    presence_tracker_generation,
    set_presence_state,
)
from app.models.game import Game
from app.models.session import GameSession, SessionSource, SessionStatus
from tests.factories import dt, make_alias, make_game, make_session, make_user

pytestmark = pytest.mark.asyncio


def _make_activity(
    spec: str | tuple[str, dict],
) -> discord.BaseActivity:
    if isinstance(spec, str):
        return discord.Game(name=spec)
    name, opts = spec
    app_id = opts.get("app_id")
    start: datetime | None = opts.get("start")
    created: datetime | None = opts.get("created_at")
    kwargs: dict = {}
    if start is not None:
        kwargs["timestamps"] = {"start": int(start.timestamp() * 1000)}
    if created is not None:
        kwargs["created_at"] = int(created.timestamp() * 1000)
    if app_id is not None:
        return discord.Activity(
            type=discord.ActivityType.playing,
            name=name,
            application_id=app_id,
            **kwargs,
        )
    return discord.Game(name=name, **kwargs)


def _member(
    discord_id: str,
    activities: list[str | tuple[str, dict] | discord.BaseActivity],
    *,
    guild: object | None = None,
) -> discord.Member:
    built = [
        act if isinstance(act, discord.BaseActivity) else _make_activity(act)
        for act in activities
    ]
    return cast(
        discord.Member,
        SimpleNamespace(
            id=int(discord_id),
            bot=False,
            activities=built,
            guild=guild,
        ),
    )


def _guild(gid: int, member_ids: list[str], *, chunked: bool = True) -> discord.Guild:
    ids = {int(uid) for uid in member_ids}
    return cast(
        discord.Guild,
        SimpleNamespace(
            id=gid,
            chunked=chunked,
            unavailable=False,
            get_member=lambda uid: object() if uid in ids else None,
        ),
    )


def _patch_queue(monkeypatch) -> None:
    monkeypatch.setattr("app.bot.reconcile.queue_enrichment", lambda _game_id: None)


def _patch_db(monkeypatch, db) -> dict[str, int]:
    opens = {"count": 0}

    @asynccontextmanager
    async def _use_db():
        opens["count"] += 1
        yield db

    monkeypatch.setattr(bot_main, "AsyncSessionLocal", _use_db)
    return opens


async def _fire(
    discord_id: str,
    before: list[str | tuple[str, dict] | discord.BaseActivity],
    after: list[str | tuple[str, dict] | discord.BaseActivity],
) -> None:
    await bot_main.on_presence_update(
        _member(discord_id, before),
        _member(discord_id, after),
    )


async def _sessions_for(db, user_id: str) -> list[GameSession]:
    result = await db.execute(
        select(GameSession)
        .where(GameSession.user_id == user_id)
        .order_by(GameSession.id)
    )
    return list(result.scalars().all())


async def test_concurrent_multiguild_switch_deduplicates_without_error_or_second_db_open(
    db, monkeypatch
):
    user = await make_user(db)
    cv = await make_game(db, "CyberVision")
    await make_alias(db, cv.id, "CyberVision")
    cp = await make_game(db, "Cyberpunk 2077")
    await make_alias(db, cp.id, "Cyberpunk 2077")
    await make_session(
        db,
        user.discord_id,
        cp.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    _patch_queue(monkeypatch)
    opens = _patch_db(monkeypatch, db)

    from app.bot import reconcile as reconcile_mod

    orig_reconcile = reconcile_mod.reconcile_user
    entered = asyncio.Event()
    release = asyncio.Event()
    reconcile_calls = {"count": 0}

    async def gated_reconcile(*args, **kwargs):
        reconcile_calls["count"] += 1
        entered.set()
        await release.wait()
        return await orig_reconcile(*args, **kwargs)

    monkeypatch.setattr(reconcile_mod, "reconcile_user", gated_reconcile)

    t1 = asyncio.create_task(_fire(user.discord_id, ["Cyberpunk 2077"], ["CyberVision"]))
    await entered.wait()
    t2 = asyncio.create_task(_fire(user.discord_id, ["Cyberpunk 2077"], ["CyberVision"]))
    t3 = asyncio.create_task(_fire(user.discord_id, ["Cyberpunk 2077"], ["CyberVision"]))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not t2.done() and not t3.done()
    release.set()
    await asyncio.gather(t1, t2, t3)

    sessions = await _sessions_for(db, user.discord_id)
    assert opens["count"] == 1
    assert reconcile_calls["count"] == 1
    assert [s.status for s in sessions] == [SessionStatus.COMPLETED, SessionStatus.ONGOING]
    assert sessions[0].game_id == cp.id
    assert sessions[1].game_id == cv.id


async def test_concurrent_multiguild_switch_protects_stitch_resume(db, monkeypatch):
    user = await make_user(db)
    cv = await make_game(db, "CyberVision")
    await make_alias(db, cv.id, "CyberVision")
    cp = await make_game(db, "Cyberpunk 2077")
    await make_alias(db, cp.id, "Cyberpunk 2077")

    cv_session = await make_session(
        db,
        user.discord_id,
        cv.id,
        start_time=dt(hours_ago=25 / 60),
        end_time=dt(hours_ago=1 / 60),
        status=SessionStatus.COMPLETED,
        source=SessionSource.BOT,
    )
    cp_session = await make_session(
        db,
        user.discord_id,
        cp.id,
        start_time=dt(hours_ago=30 / 3600),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    _patch_queue(monkeypatch)
    opens = _patch_db(monkeypatch, db)

    from app.bot import reconcile as reconcile_mod

    orig_reconcile = reconcile_mod.reconcile_user
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated_reconcile(*args, **kwargs):
        entered.set()
        await release.wait()
        return await orig_reconcile(*args, **kwargs)

    monkeypatch.setattr(reconcile_mod, "reconcile_user", gated_reconcile)

    t1 = asyncio.create_task(_fire(user.discord_id, ["Cyberpunk 2077"], ["CyberVision"]))
    await entered.wait()
    t2 = asyncio.create_task(_fire(user.discord_id, ["Cyberpunk 2077"], ["CyberVision"]))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not t2.done()
    release.set()
    await asyncio.gather(t1, t2)

    await db.refresh(cv_session)
    await db.refresh(cp_session)
    sessions = await _sessions_for(db, user.discord_id)
    assert opens["count"] == 1
    assert cv_session.status == SessionStatus.ONGOING
    assert cv_session.notes is None
    assert cp_session.status == SessionStatus.COMPLETED
    assert not any(s.status == SessionStatus.ERROR for s in sessions)


async def test_multiguild_in_order_rapid_round_trip(db, monkeypatch):
    user = await make_user(db)
    _patch_queue(monkeypatch)
    opens = _patch_db(monkeypatch, db)

    transitions = [
        ([], ["Alpha"]),
        (["Alpha"], ["Beta"]),
        (["Beta"], ["Alpha"]),
        (["Alpha"], ["Beta"]),
    ]
    for before, after in transitions:
        await asyncio.gather(
            _fire(user.discord_id, before, after),
            _fire(user.discord_id, before, after),
        )

    sessions = await _sessions_for(db, user.discord_id)
    assert opens["count"] == 4
    assert not any(s.status == SessionStatus.ERROR for s in sessions)
    ongoing = [s for s in sessions if s.status == SessionStatus.ONGOING]
    assert len(ongoing) == 1
    beta = await db.get(Game, ongoing[0].game_id)
    assert beta is not None and beta.primary_name == "Beta"


async def test_lagging_unchanged_set_ticks_open_zero_db_sessions(db, monkeypatch):
    u1 = await make_user(db, discord_id="111111111111111111", username="u1")
    u2 = await make_user(db, discord_id="222222222222222222", username="u2")
    u3 = await make_user(db, discord_id="333333333333333333", username="u3")
    _patch_queue(monkeypatch)
    opens = _patch_db(monkeypatch, db)

    await _fire(u1.discord_id, [], ["Alpha"])
    await _fire(u1.discord_id, ["Alpha"], [])
    assert get_presence_state(u1.discord_id) == UserPresenceState((), None)

    opens["count"] = 0
    await _fire(u1.discord_id, ["Alpha"], [("Alpha", {"app_id": 10**16})])
    assert opens["count"] == 0
    assert get_presence_state(u1.discord_id) == UserPresenceState((), None)

    await _fire(u2.discord_id, [], ["WE"])
    await _fire(u2.discord_id, ["WE"], ["WE", "RimWorld"])
    await _fire(u2.discord_id, ["WE", "RimWorld"], ["RimWorld"])
    assert get_presence_state(u2.discord_id) == UserPresenceState(("RimWorld",), None)

    opens["count"] = 0
    await _fire(u2.discord_id, ["WE", "RimWorld"], ["RimWorld", "WE"])
    assert opens["count"] == 0
    assert get_presence_state(u2.discord_id) == UserPresenceState(("RimWorld",), None)

    await _fire(u3.discord_id, [], ["Alpha"])
    await _fire(u3.discord_id, ["Alpha"], ["Beta"])
    assert get_presence_state(u3.discord_id) == UserPresenceState(("Beta",), None)

    opens["count"] = 0
    await _fire(u3.discord_id, ["Alpha"], ["Alpha"])
    assert opens["count"] == 0
    assert get_presence_state(u3.discord_id) == UserPresenceState(("Beta",), None)
    u3_sessions = await _sessions_for(db, u3.discord_id)
    assert [s.status for s in u3_sessions] == [SessionStatus.COMPLETED, SessionStatus.ONGOING]
    beta = await db.get(Game, u3_sessions[1].game_id)
    assert beta is not None and beta.primary_name == "Beta"


async def test_multi_activity_tracked_stays_ongoing_on_background_exit_then_completes(
    db, monkeypatch
):
    user = await make_user(db)
    _patch_queue(monkeypatch)
    opens = _patch_db(monkeypatch, db)

    await _fire(user.discord_id, [], ["WE"])
    await _fire(user.discord_id, ["WE"], ["WE", "RimWorld"])

    opens["count"] = 0
    await _fire(user.discord_id, ["WE", "RimWorld"], ["RimWorld", "WE"])
    await _fire(user.discord_id, ["RimWorld", "WE"], ["RimWorld"])
    assert opens["count"] == 0

    mid_sessions = await _sessions_for(db, user.discord_id)
    assert [s.status for s in mid_sessions] == [SessionStatus.COMPLETED, SessionStatus.ONGOING]
    rim_game = await db.get(Game, mid_sessions[1].game_id)
    assert rim_game is not None and rim_game.primary_name == "RimWorld"

    await _fire(user.discord_id, ["RimWorld"], [])
    final_sessions = await _sessions_for(db, user.discord_id)
    assert [s.status for s in final_sessions] == [
        SessionStatus.COMPLETED,
        SessionStatus.COMPLETED,
    ]
    assert get_presence_state(user.discord_id) == UserPresenceState((), None)


async def test_multi_activity_two_app_lifecycle_and_exit_to_background(db, monkeypatch):
    user = await make_user(db)
    _patch_queue(monkeypatch)
    opens = _patch_db(monkeypatch, db)
    t1 = dt(hours_ago=2).replace(microsecond=0)
    t_switch = dt(hours_ago=10 / 60).replace(microsecond=0)
    we_started = ("WE", {"start": t1, "created_at": t1})

    await _fire(user.discord_id, [], [we_started])
    await _fire(user.discord_id, [we_started], [we_started, "RimWorld"])

    # Backdate the switch 10 minutes so WE's completed row is outside the 180s stitch window.
    initial = await _sessions_for(db, user.discord_id)
    assert len(initial) == 2
    initial[0].end_time = t_switch
    initial[0].duration_seconds = int((t_switch - t1).total_seconds())
    initial[1].start_time = t_switch
    await db.commit()

    opens["count"] = 0
    await _fire(user.discord_id, [we_started, "RimWorld"], ["RimWorld", we_started])
    assert opens["count"] == 0

    await _fire(user.discord_id, ["RimWorld", we_started], [we_started])

    sessions = await _sessions_for(db, user.discord_id)
    assert not any(s.status == SessionStatus.ERROR for s in sessions)
    by_name: dict[str, list[GameSession]] = {}
    for s in sessions:
        game = await db.get(Game, s.game_id)
        assert game is not None
        by_name.setdefault(game.primary_name, []).append(s)

    assert [s.status for s in by_name["RimWorld"]] == [SessionStatus.COMPLETED]
    assert [s.status for s in by_name["WE"]] == [SessionStatus.COMPLETED, SessionStatus.ONGOING]
    assert by_name["WE"][0].start_time == t1
    assert by_name["WE"][1].start_time > t1


async def test_simultaneous_multi_add_on_seeded_empty_picks_latest_created_at(db, monkeypatch):
    user = await make_user(db)
    _patch_queue(monkeypatch)
    _patch_db(monkeypatch, db)
    t1 = dt(hours_ago=2).replace(microsecond=0)
    t2 = dt(hours_ago=1).replace(microsecond=0)

    set_presence_state(user.discord_id, UserPresenceState((), None))
    await _fire(
        user.discord_id,
        [],
        [
            ("WE", {"created_at": t1, "start": t1}),
            ("RimWorld", {"created_at": t2, "start": t2}),
        ],
    )

    sessions = await _sessions_for(db, user.discord_id)
    assert len(sessions) == 1
    assert sessions[0].status == SessionStatus.ONGOING
    assert sessions[0].start_time == t2
    game = await db.get(Game, sessions[0].game_id)
    assert game is not None and game.primary_name == "RimWorld"


async def test_three_app_stack_with_merged_alias_keeps_cyberpunk_unbroken(db, monkeypatch):
    user = await make_user(db)
    we_game = await make_game(db, "WE")
    await make_alias(db, we_game.id, "WE")
    cp_game = await make_game(db, "Cyberpunk 2077")
    await make_alias(db, cp_game.id, "Cyberpunk 2077")
    await make_alias(db, cp_game.id, "CyberVision")
    _patch_queue(monkeypatch)
    _patch_db(monkeypatch, db)

    t_we = dt(hours_ago=2).replace(microsecond=0)
    we = ("WE", {"start": t_we})

    await _fire(user.discord_id, [], [we])
    await _fire(user.discord_id, [we], [we, "Cyberpunk 2077"])
    await _fire(user.discord_id, [we, "Cyberpunk 2077"], [we, "Cyberpunk 2077", "CyberVision"])
    await _fire(user.discord_id, [we, "Cyberpunk 2077", "CyberVision"], [we, "Cyberpunk 2077"])

    mid_sessions = await _sessions_for(db, user.discord_id)
    mid_cp = [s for s in mid_sessions if s.game_id == cp_game.id]
    mid_we = [s for s in mid_sessions if s.game_id != cp_game.id]
    assert len(mid_cp) == 1
    assert mid_cp[0].status == SessionStatus.ONGOING
    assert mid_cp[0].end_time is None
    assert len(mid_we) == 1
    assert mid_we[0].status == SessionStatus.COMPLETED

    await _fire(user.discord_id, [we, "Cyberpunk 2077"], [we])

    final_sessions = await _sessions_for(db, user.discord_id)
    assert not any(s.status == SessionStatus.ERROR for s in final_sessions)
    final_cp = [s for s in final_sessions if s.game_id == cp_game.id]
    assert len(final_cp) == 1
    assert final_cp[0].status == SessionStatus.COMPLETED
    ongoing = [s for s in final_sessions if s.status == SessionStatus.ONGOING]
    assert len(ongoing) == 1
    assert ongoing[0].game_id == we_game.id


async def test_unseeded_multi_activity_recovery_all_three_subcases(db, monkeypatch):
    _patch_queue(monkeypatch)
    _patch_db(monkeypatch, db)

    from app.bot import reconcile as reconcile_mod

    orig_reconcile = reconcile_mod.reconcile_user
    calls = {"n": 0}

    async def counting_reconcile(*args, **kwargs):
        calls["n"] += 1
        return await orig_reconcile(*args, **kwargs)

    monkeypatch.setattr(reconcile_mod, "reconcile_user", counting_reconcile)

    we = await make_game(db, "WE")
    await make_alias(db, we.id, "WE")
    rim = await make_game(db, "RimWorld")
    rim_alias = await make_alias(db, rim.id, "RimWorld")
    hades = await make_game(db, "Hades")
    await make_alias(db, hades.id, "Hades")

    # Subcase A: ONGOING=RimWorld, [WE, RimWorld(app_id)] -> [RimWorld(app_id)]
    u1 = await make_user(db, discord_id="111111111111111111", username="u1")
    s1 = await make_session(
        db,
        u1.discord_id,
        rim.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    rim_act = ("RimWorld", {"app_id": 10**16})
    await _fire(u1.discord_id, ["WE", rim_act], [rim_act])

    await db.refresh(s1)
    await db.refresh(rim_alias)
    assert s1.status == SessionStatus.ONGOING
    assert rim_alias.application_id == "10000000000000000"
    assert calls["n"] == 0
    assert get_presence_state(u1.discord_id) == UserPresenceState(
        ("RimWorld",), "10000000000000000"
    )

    # Subcase B: ONGOING=RimWorld, [WE, RimWorld] -> [WE]
    u2 = await make_user(db, discord_id="222222222222222222", username="u2")
    s2 = await make_session(
        db,
        u2.discord_id,
        rim.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    calls["n"] = 0
    await _fire(u2.discord_id, ["WE", "RimWorld"], ["WE"])

    await db.refresh(s2)
    u2_sessions = await _sessions_for(db, u2.discord_id)
    assert calls["n"] == 1
    assert s2.status == SessionStatus.COMPLETED
    assert not any(s.status == SessionStatus.ERROR for s in u2_sessions)
    assert [s.status for s in u2_sessions] == [SessionStatus.COMPLETED, SessionStatus.ONGOING]
    assert u2_sessions[1].game_id == we.id
    assert get_presence_state(u2.discord_id) == UserPresenceState(
        active=("WE",), tracked_application_id=None
    )

    # Subcase C: stale ONGOING=Hades, [WE, RimWorld] -> [WE]
    u3 = await make_user(db, discord_id="333333333333333333", username="u3")
    s3 = await make_session(
        db,
        u3.discord_id,
        hades.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    calls["n"] = 0
    await _fire(u3.discord_id, ["WE", "RimWorld"], ["WE"])

    await db.refresh(s3)
    u3_sessions = await _sessions_for(db, u3.discord_id)
    assert calls["n"] == 1
    assert s3.status == SessionStatus.ERROR
    assert [s.status for s in u3_sessions] == [SessionStatus.ERROR, SessionStatus.ONGOING]
    assert u3_sessions[1].game_id == we.id
    assert get_presence_state(u3.discord_id) == UserPresenceState(
        active=("WE",), tracked_application_id=None
    )


async def test_reconnect_on_ready_clears_stale_state_and_blocks_inflight_writeback(
    db, monkeypatch
):
    user = await make_user(db)
    hades = await make_game(db, "Hades")
    await make_alias(db, hades.id, "Hades")
    stale_hades = await make_session(
        db,
        user.discord_id,
        hades.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    _patch_queue(monkeypatch)
    _patch_db(monkeypatch, db)

    set_presence_state(user.discord_id, UserPresenceState(("Hades",), None))
    old_gen = presence_tracker_generation()

    monkeypatch.setattr(bot_main, "_startup_reconciliation_done", True)
    monkeypatch.setattr(bot_main, "_startup_reconciliation_running", False)
    monkeypatch.setattr(bot_main, "_views_registered", True)
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(bot_main, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(bot_main, "_heartbeat_loop", MagicMock(is_running=lambda: True))
    monkeypatch.setattr(bot_main, "_membership_rebuild_loop", MagicMock(is_running=lambda: True))
    monkeypatch.setattr(bot_main, "_rebuild_membership", AsyncMock())
    monkeypatch.setattr(bot_main.settings, "discord_guild_ids", "")

    sync_entered = asyncio.Event()
    sync_release = asyncio.Event()

    async def gated_sync(*_args, **_kwargs):
        sync_entered.set()
        await sync_release.wait()

    monkeypatch.setattr(bot_main.tree, "sync", gated_sync)

    ready_task = asyncio.create_task(bot_main.on_ready())
    await sync_entered.wait()

    assert get_presence_state(user.discord_id) is None
    set_presence_state(
        user.discord_id,
        UserPresenceState(("Hades",), None),
        expected_generation=old_gen,
    )
    assert get_presence_state(user.discord_id) is None

    await _fire(user.discord_id, ["Celeste"], ["Hades"])

    sync_release.set()
    await ready_task

    await db.refresh(stale_hades)
    assert stale_hades.status == SessionStatus.ERROR
    sessions = await _sessions_for(db, user.discord_id)
    assert [s.status for s in sessions] == [SessionStatus.ERROR, SessionStatus.ONGOING]
    assert get_presence_state(user.discord_id) == UserPresenceState(("Hades",), None)


async def test_guild_departures_clear_last_guild_including_inflight_and_keep_remaining_guild(
    db, monkeypatch
):
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(bot_main, "get_redis", lambda: fake_redis)
    _patch_queue(monkeypatch)
    _patch_db(monkeypatch, db)

    # 1. on_member_remove keeps state when visible in guild 2
    u1 = "111111111111111111"
    g1 = _guild(1, [u1])
    g2 = _guild(2, [u1])
    set_presence_state(u1, UserPresenceState(("Hades",), None))

    with patch.object(discord.Client, "guilds", new_callable=PropertyMock, return_value=[g1, g2]):
        await bot_main.on_member_remove(_member(u1, [], guild=g1))

    assert get_presence_state(u1) == UserPresenceState(("Hades",), None)

    # 2. on_member_remove clears state even when unseeded on_presence_update is suspended in DB I/O
    u2 = await make_user(db, discord_id="222222222222222222", username="u2")
    g_only = _guild(10, [u2.discord_id])
    from app.bot import reconcile as reconcile_mod

    orig_reconcile = reconcile_mod.reconcile_user
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated_reconcile(*args, **kwargs):
        entered.set()
        await release.wait()
        return await orig_reconcile(*args, **kwargs)

    monkeypatch.setattr(reconcile_mod, "reconcile_user", gated_reconcile)

    with patch.object(discord.Client, "guilds", new_callable=PropertyMock, return_value=[g_only]):
        p_task = asyncio.create_task(_fire(u2.discord_id, [], ["Hades"]))
        await entered.wait()
        r_task = asyncio.create_task(
            bot_main.on_member_remove(_member(u2.discord_id, [], guild=g_only))
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not r_task.done()
        release.set()
        await asyncio.gather(p_task, r_task)

    assert get_presence_state(u2.discord_id) is None

    # 3. on_guild_remove keeps/clears based on remaining guilds
    u_keep = "333333333333333333"
    u_clear = "444444444444444444"
    remaining = _guild(20, [u_keep])
    departed = _guild(21, [])
    set_presence_state(u_keep, UserPresenceState(("Hades",), None))
    set_presence_state(u_clear, UserPresenceState(("Hades",), None))
    monkeypatch.setattr(bot_main, "_rebuild_membership", AsyncMock())

    with patch.object(
        discord.Client, "guilds", new_callable=PropertyMock, return_value=[remaining]
    ):
        await bot_main.on_guild_remove(departed)

    assert get_presence_state(u_keep) == UserPresenceState(("Hades",), None)
    assert get_presence_state(u_clear) is None


async def test_db_error_clears_tracker_and_non_playing_or_untracked_stay_isolated(
    db, monkeypatch
):
    user = await make_user(db)
    hades = await make_game(db, "Hades")
    session = await make_session(
        db,
        user.discord_id,
        hades.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    _patch_queue(monkeypatch)
    opens = _patch_db(monkeypatch, db)

    # 1. Non-playing ([], []) doesn't stop active session or open DB
    set_presence_state(user.discord_id, UserPresenceState(("Hades",), None))
    streaming = discord.Streaming(name="Twitch", url="https://twitch.tv/test")
    await _fire(user.discord_id, [streaming], [])
    await db.refresh(session)
    assert opens["count"] == 0
    assert session.status == SessionStatus.ONGOING
    assert get_presence_state(user.discord_id) == UserPresenceState(("Hades",), None)

    # 2. DB error inside reconcile_user clears tracker
    from app.bot import reconcile as reconcile_mod

    async def boom(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(reconcile_mod, "reconcile_user", boom)
    with pytest.raises(RuntimeError, match="db down"):
        await _fire(user.discord_id, ["Hades"], ["Celeste"])
    assert get_presence_state(user.discord_id) is None

    # 3. Untracked user same-set tick allocates no lock; transitions leave tracker empty
    untracked_id = "999999999999999999"
    await _fire(untracked_id, ["Hades"], ["Hades"])
    assert untracked_id not in session_lock._user_locks
    assert get_presence_state(untracked_id) is None

    await _fire(untracked_id, [], ["Hades"])
    assert get_presence_state(untracked_id) is None


async def test_first_boot_on_ready_does_not_overwrite_live_transition_during_tree_sync(
    db, monkeypatch
):
    user = await make_user(db)
    alpha = await make_game(db, "Alpha")
    await make_alias(db, alpha.id, "Alpha")
    beta = await make_game(db, "Beta")
    await make_alias(db, beta.id, "Beta")
    alpha_session = await make_session(
        db,
        user.discord_id,
        alpha.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    _patch_queue(monkeypatch)
    _patch_db(monkeypatch, db)

    monkeypatch.setattr(bot_main, "_startup_reconciliation_done", False)
    monkeypatch.setattr(bot_main, "_startup_reconciliation_running", False)
    monkeypatch.setattr(bot_main, "_views_registered", True)
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(bot_main, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(bot_main, "_heartbeat_loop", MagicMock(is_running=lambda: True))
    monkeypatch.setattr(bot_main, "_membership_rebuild_loop", MagicMock(is_running=lambda: True))
    monkeypatch.setattr(bot_main, "_rebuild_membership", AsyncMock())
    monkeypatch.setattr(bot_main.settings, "discord_guild_ids", "")

    sync_entered = asyncio.Event()
    sync_release = asyncio.Event()

    async def gated_sync(*_args, **_kwargs):
        sync_entered.set()
        await sync_release.wait()

    monkeypatch.setattr(bot_main.tree, "sync", gated_sync)

    uid = int(user.discord_id)
    g1_member = _member(user.discord_id, ["Alpha"])
    g2_member = _member(user.discord_id, ["Alpha"])
    g1_ns = SimpleNamespace(
        id=1,
        chunked=True,
        unavailable=False,
        members=[g1_member],
        get_member=lambda member_id: g1_ns.members[0] if member_id == uid else None,
    )
    g2_ns = SimpleNamespace(
        id=2,
        chunked=True,
        unavailable=False,
        members=[g2_member],
        get_member=lambda member_id: g2_ns.members[0] if member_id == uid else None,
    )
    guilds = [cast(discord.Guild, g2_ns), cast(discord.Guild, g1_ns)]

    with patch.object(discord.Client, "guilds", new_callable=PropertyMock, return_value=guilds):
        ready_task = asyncio.create_task(bot_main.on_ready())
        await sync_entered.wait()

        after_m = _member(user.discord_id, ["Beta"], guild=g1_ns)
        g1_ns.members = [after_m]
        await bot_main.on_presence_update(g1_member, after_m)

        sync_release.set()
        await ready_task

    await db.refresh(alpha_session)
    assert alpha_session.status == SessionStatus.COMPLETED
    sessions = await _sessions_for(db, user.discord_id)
    assert [s.status for s in sessions] == [SessionStatus.COMPLETED, SessionStatus.ONGOING]
    assert not any(s.status == SessionStatus.ERROR for s in sessions)
    beta_game = await db.get(Game, sessions[1].game_id)
    assert beta_game is not None and beta_game.primary_name == "Beta"
    assert get_presence_state(user.discord_id) == UserPresenceState(("Beta",), None)
    assert bot_main._startup_reconciliation_done is True
