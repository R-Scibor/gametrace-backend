"""
tests/bot/test_self_healing.py

Phase 2 — integration tests for run_self_healing(db, guilds).
Uses real test DB + mocked Discord guilds/members.
"""
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import cast
from unittest.mock import MagicMock

import discord
import pytest
from sqlalchemy import select, update

import app.bot.main as bot_main
from app.bot.presence_tracker import (
    UserPresenceState,
    get_presence_state,
    set_presence_state,
)
from app.bot.self_healing import _reconcile_startup, run_self_healing
from app.models.game import Game
from app.models.session import GameSession, SessionSource, SessionStatus
from tests.factories import dt, make_alias, make_game, make_session, make_user

# ── Guild / member helpers ────────────────────────────────────────────────────

def _guild(discord_id: str, game_name: str | None) -> MagicMock:
    """Mock guild where discord_id is playing game_name (or nothing)."""
    member = MagicMock(spec=discord.Member)
    member.id = int(discord_id)
    member.bot = False
    member.activities = [discord.Game(name=game_name)] if game_name else []

    guild = MagicMock(spec=discord.Guild)
    guild.members = [member]
    guild.get_member.side_effect = lambda uid: member if uid == int(discord_id) else None
    return guild


def _absent_guild() -> MagicMock:
    """Mock guild where no member is found."""
    guild = MagicMock(spec=discord.Guild)
    guild.members = []
    guild.get_member.return_value = None
    return guild


def _member_acts(discord_id: str, activities: list[discord.BaseActivity]) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = int(discord_id)
    member.bot = False
    member.activities = activities
    return cast(discord.Member, member)


def _guild_acts(discord_id: str, activities: list[discord.BaseActivity]) -> discord.Guild:
    member = _member_acts(discord_id, activities)
    guild = MagicMock(spec=discord.Guild)
    guild.members = [member]
    guild.get_member.side_effect = lambda uid: member if uid == int(discord_id) else None
    return cast(discord.Guild, guild)


def _game_act(
    name: str,
    *,
    start: datetime | None = None,
    created_at: datetime | None = None,
) -> discord.Game:
    kwargs: dict = {}
    if start is not None:
        kwargs["timestamps"] = {"start": int(start.timestamp() * 1000)}
    if created_at is not None:
        kwargs["created_at"] = int(created_at.timestamp() * 1000)
    return discord.Game(name=name, **kwargs)


def _patch_bot_db(monkeypatch, db) -> dict[str, int]:
    opens = {"count": 0}

    @asynccontextmanager
    async def _use_db():
        opens["count"] += 1
        yield db

    monkeypatch.setattr(bot_main, "AsyncSessionLocal", _use_db)
    monkeypatch.setattr("app.bot.reconcile.queue_enrichment", lambda _game_id: None)
    return opens


# ── Tests ─────────────────────────────────────────────────────────────────────

async def test_no_ongoing_sessions_is_noop(db):
    user = await make_user(db)
    game = await make_game(db)
    await make_session(db, user.discord_id, game.id, dt(hours_ago=3), dt(hours_ago=2))

    await run_self_healing(db, guilds=[])  # no guilds, no ongoing — nothing to do


async def test_member_not_found_errors_session(db):
    user = await make_user(db)
    game = await make_game(db, "Hades")
    session = await make_session(
        db, user.discord_id, game.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )

    await run_self_healing(db, guilds=[_absent_guild()])

    await db.refresh(session)
    assert session.status == SessionStatus.ERROR
    assert "not found" in session.notes


async def test_same_game_keeps_ongoing(db):
    user = await make_user(db)
    game = await make_game(db, "Hades")
    await make_alias(db, game.id, "Hades.exe")
    await make_alias(db, game.id, "Hades Steam")
    session = await make_session(
        db, user.discord_id, game.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )

    await run_self_healing(db, guilds=[_guild(user.discord_id, "Hades Steam")])

    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING
    assert session.notes is None


async def test_same_game_over_12h_stays_ongoing(db):
    user = await make_user(db)
    game = await make_game(db, "Hades")
    await make_alias(db, game.id, "Hades.exe")
    session = await make_session(
        db, user.discord_id, game.id,
        start_time=dt(hours_ago=13),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    original_start = session.start_time

    await run_self_healing(db, guilds=[_guild(user.discord_id, "Hades.exe")])

    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING
    assert session.start_time == original_start
    assert session.notes is None
    rows = (
        await db.execute(select(GameSession).where(GameSession.user_id == user.discord_id))
    ).scalars().all()
    assert len(list(rows)) == 1


async def test_startup_ignores_a_non_bot_ongoing(db):
    user = await make_user(db)
    game = await make_game(db, "Hades")
    session = await make_session(
        db, user.discord_id, game.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.MANUAL,
    )

    await run_self_healing(db, guilds=[_guild(user.discord_id, None)])

    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING
    assert session.notes is None


async def test_same_game_under_12h_stays_ongoing(db):
    """A session under 12h whose alias matches stays ONGOING. Age is not what keeps it."""
    user = await make_user(db)
    game = await make_game(db, "Hades")
    await make_alias(db, game.id, "Hades.exe")
    session = await make_session(
        db, user.discord_id, game.id,
        start_time=dt(hours_ago=11),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )

    await run_self_healing(db, guilds=[_guild(user.discord_id, "Hades.exe")])

    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING


async def test_different_game_errors_old_starts_new(db):
    user = await make_user(db)
    game = await make_game(db, "Hades")
    old_session = await make_session(
        db, user.discord_id, game.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )

    await run_self_healing(db, guilds=[_guild(user.discord_id, "Minecraft")])

    await db.refresh(old_session)
    assert old_session.status == SessionStatus.ERROR

    result = await db.execute(
        select(GameSession).where(
            GameSession.user_id == user.discord_id,
            GameSession.status == SessionStatus.ONGOING,
        )
    )
    new_session = result.scalar_one()
    new_game = await db.get(Game, new_session.game_id)
    assert new_game.primary_name == "Minecraft"
    assert old_session.end_time is None
    assert old_session.notes == (
        "Self-Healing: bot restarted, player switched from 'Hades' to 'Minecraft'."
    )
    assert new_session.id != old_session.id


async def test_no_game_playing_errors_session(db):
    user = await make_user(db)
    game = await make_game(db, "Hades")
    session = await make_session(
        db, user.discord_id, game.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )

    await run_self_healing(db, guilds=[_guild(user.discord_id, None)])

    await db.refresh(session)
    assert session.status == SessionStatus.ERROR
    assert "no longer in-game" in session.notes


async def test_multiple_sessions_each_reconciled(db):
    """3 ONGOING sessions for 3 users — each processed independently."""
    game = await make_game(db, "Hades")
    users = [
        await make_user(db, discord_id=f"11111111111111111{i}", username=f"user{i}")
        for i in range(3)
    ]
    sessions = [
        await make_session(
            db, u.discord_id, game.id,
            start_time=dt(hours_ago=1),
            status=SessionStatus.ONGOING,
            source=SessionSource.BOT,
        )
        for u in users
    ]

    guilds = [_guild(u.discord_id, None) for u in users]
    await run_self_healing(db, guilds=guilds)

    for s in sessions:
        await db.refresh(s)
        assert s.status == SessionStatus.ERROR


async def test_self_healing_skips_a_session_completed_inside_the_lock(db, monkeypatch):
    user = await make_user(db)
    game = await make_game(db, "Hades")
    session = await make_session(
        db,
        user.discord_id,
        game.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    session_id = session.id
    user_id = user.discord_id

    @asynccontextmanager
    async def _complete_inside_lock(db_session, _user_id):
        await db_session.execute(
            update(GameSession)
            .where(GameSession.id == session_id)
            .values(
                status=SessionStatus.COMPLETED,
                end_time=datetime.now(UTC),
                duration_seconds=3600,
            ),
            execution_options={"synchronize_session": False},
        )
        await db_session.commit()
        yield

    monkeypatch.setattr("app.bot.self_healing.user_session_lock", _complete_inside_lock)

    await run_self_healing(db, guilds=[])

    await db.refresh(session)
    assert session.status == SessionStatus.COMPLETED
    assert session.notes is None
    rows = await db.execute(select(GameSession).where(GameSession.user_id == user_id))
    assert len(rows.scalars().all()) == 1


async def test_next_user_is_reconciled_after_a_rolled_back_start(db, monkeypatch):
    """A start that rolls back must not expire the next candidate's user id."""
    user_a = await make_user(db, discord_id="111111111111111101", username="user-a")
    user_b = await make_user(db, discord_id="111111111111111102", username="user-b")
    a_id = user_a.discord_id
    b_id = user_b.discord_id
    game = await make_game(db, "Hades")
    session_a = await make_session(
        db,
        a_id,
        game.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    session_b = await make_session(
        db,
        b_id,
        game.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )

    from app.bot.session_manager import start_session as real_start_session

    async def start_session(db_session, user_id, game_id, **kwargs):
        if user_id == a_id:
            return None
        return await real_start_session(db_session, user_id, game_id, **kwargs)

    monkeypatch.setattr("app.bot.reconcile.start_session", start_session)

    await run_self_healing(
        db,
        guilds=[_guild(a_id, "Minecraft"), _guild(b_id, None)],
    )

    await db.refresh(session_b)
    assert session_b.status == SessionStatus.ERROR
    assert session_b.notes == "Self-Healing: bot restarted, player is no longer in-game."
    await db.refresh(session_a)
    assert session_a.status == SessionStatus.ERROR
    ongoing_a = (
        await db.execute(
            select(GameSession).where(
                GameSession.user_id == a_id,
                GameSession.status == SessionStatus.ONGOING,
            )
        )
    ).scalars().all()
    assert list(ongoing_a) == []


async def test_startup_pass1_seeds_created_at_order_for_three_apps_and_keeps_cp_on_cv_exit(
    db, monkeypatch
):
    user = await make_user(db)
    we = await make_game(db, "Wallpaper Engine")
    await make_alias(db, we.id, "Wallpaper Engine")
    cp = await make_game(db, "Cyberpunk 2077")
    await make_alias(db, cp.id, "Cyberpunk 2077")
    await make_alias(db, cp.id, "CyberVision")
    session = await make_session(
        db,
        user.discord_id,
        cp.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    _patch_bot_db(monkeypatch, db)

    t1 = dt(hours_ago=3)
    t2 = dt(hours_ago=2)
    t3 = dt(hours_ago=1)
    act_we = _game_act("Wallpaper Engine", created_at=t1)
    act_cv = _game_act("CyberVision", created_at=t3)
    act_cp = _game_act("Cyberpunk 2077", created_at=t2)

    await run_self_healing(db, guilds=[_guild_acts(user.discord_id, [act_we, act_cv, act_cp])])

    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING
    assert get_presence_state(user.discord_id) == UserPresenceState(
        ("Wallpaper Engine", "Cyberpunk 2077", "CyberVision"),
        None,
    )

    await bot_main.on_presence_update(
        _member_acts(user.discord_id, [act_we, act_cv, act_cp]),
        _member_acts(user.discord_id, [act_we, act_cp]),
    )

    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING
    rows = (
        await db.execute(select(GameSession).where(GameSession.user_id == user.discord_id))
    ).scalars().all()
    assert len(list(rows)) == 1
    assert get_presence_state(user.discord_id) == UserPresenceState(
        ("Wallpaper Engine", "Cyberpunk 2077"),
        None,
    )


async def test_startup_pass1_two_apps_seeds_tracker_so_live_reorder_is_noop(db, monkeypatch):
    user = await make_user(db)
    rim = await make_game(db, "RimWorld")
    await make_alias(db, rim.id, "RimWorld")
    session = await make_session(
        db,
        user.discord_id,
        rim.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    opens = _patch_bot_db(monkeypatch, db)

    act_we = _game_act("Wallpaper Engine")
    act_rim = _game_act("RimWorld")

    await run_self_healing(db, guilds=[_guild_acts(user.discord_id, [act_we, act_rim])])

    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING
    assert get_presence_state(user.discord_id) == UserPresenceState(
        ("Wallpaper Engine", "RimWorld"),
        None,
    )

    opens["count"] = 0
    await bot_main.on_presence_update(
        _member_acts(user.discord_id, [act_we, act_rim]),
        _member_acts(user.discord_id, [act_rim, act_we]),
    )

    assert opens["count"] == 0
    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING
    assert get_presence_state(user.discord_id) == UserPresenceState(
        ("Wallpaper Engine", "RimWorld"),
        None,
    )


async def test_startup_pass2_no_ongoing_picks_latest_created_at(db, monkeypatch):
    user = await make_user(db)
    monkeypatch.setattr("app.bot.reconcile.queue_enrichment", lambda _game_id: None)
    t_old = dt(hours_ago=12).replace(microsecond=0)
    t_new = dt(hours_ago=10 / 60).replace(microsecond=0)

    act_we = _game_act("Wallpaper Engine", start=t_old, created_at=t_old)
    act_rim = _game_act("RimWorld", start=t_new, created_at=t_new)

    await run_self_healing(db, guilds=[_guild_acts(user.discord_id, [act_we, act_rim])])

    rows = list(
        (await db.execute(select(GameSession).where(GameSession.user_id == user.discord_id)))
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].status == SessionStatus.ONGOING
    assert rows[0].start_time == t_new
    game = await db.get(Game, rows[0].game_id)
    assert game is not None and game.primary_name == "RimWorld"
    assert get_presence_state(user.discord_id) == UserPresenceState(
        ("Wallpaper Engine", "RimWorld"),
        None,
    )


async def test_startup_pass2_race_matches_existing_ongoing_activity(db):
    user = await make_user(db)
    rim = await make_game(db, "RimWorld")
    await make_alias(db, rim.id, "RimWorld")
    session = await make_session(
        db,
        user.discord_id,
        rim.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    guild = _guild_acts(
        user.discord_id,
        [_game_act("Wallpaper Engine"), _game_act("RimWorld")],
    )

    await _reconcile_startup(db, [guild], user.discord_id, datetime.now(UTC), start_missing=True)

    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING
    rows = list(
        (await db.execute(select(GameSession).where(GameSession.user_id == user.discord_id)))
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert get_presence_state(user.discord_id) == UserPresenceState(
        ("Wallpaper Engine", "RimWorld"),
        None,
    )


async def test_startup_exception_clears_tracker_and_multiguild_merges_activities(db, monkeypatch):
    # (a) Multi-guild activity merge: Guild 1 has [WE], Guild 2 has [WE, RimWorld].
    user = await make_user(db)
    rim = await make_game(db, "RimWorld")
    await make_alias(db, rim.id, "RimWorld")
    session = await make_session(
        db,
        user.discord_id,
        rim.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    g1 = _guild_acts(user.discord_id, [_game_act("Wallpaper Engine")])
    g2 = _guild_acts(user.discord_id, [_game_act("Wallpaper Engine"), _game_act("RimWorld")])

    await run_self_healing(db, guilds=[g1, g2])

    await db.refresh(session)
    assert session.status == SessionStatus.ONGOING
    assert get_presence_state(user.discord_id) == UserPresenceState(
        ("Wallpaper Engine", "RimWorld"),
        None,
    )

    # (b) _reconcile_startup clears tracker state if reconcile_user raises.
    user2 = await make_user(db, discord_id="222222222222222222", username="u2")
    g_u2 = _guild_acts(user2.discord_id, [_game_act("RimWorld")])

    async def boom(*_args, **_kwargs):
        set_presence_state(user2.discord_id, UserPresenceState(("RimWorld",), None))
        raise RuntimeError("db down")

    monkeypatch.setattr("app.bot.self_healing.reconcile_user", boom)

    with pytest.raises(RuntimeError, match="db down"):
        await _reconcile_startup(db, [g_u2], user2.discord_id, datetime.now(UTC))

    assert get_presence_state(user2.discord_id) is None
