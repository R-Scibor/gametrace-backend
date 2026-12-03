"""Unit and DB tests for app/bot/presence_tracker.py."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone

from app.bot.activity import PlayingActivity
from app.bot.presence_tracker import (
    UserPresenceState,
    clear_presence_state,
    get_presence_state,
    match_ongoing_activity,
    order_by_recency,
    presence_tracker_generation,
    reset_presence_tracker,
    resolve_transition,
    set_presence_state,
    state_from_activities,
    tracked_presence_user_ids,
)
from app.models.session import SessionSource, SessionStatus
from tests.factories import dt, make_alias, make_game, make_session, make_user

T1 = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
T2 = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)
T3 = datetime(2026, 12, 3, 18, 1, tzinfo=UTC)


def _act(
    name: str,
    *,
    app_id: str | None = None,
    started_at: datetime | None = None,
    created_at: datetime | None = None,
) -> PlayingActivity:
    return PlayingActivity(
        name=name,
        application_id=app_id,
        started_at=started_at,
        created_at=created_at,
    )


def test_order_by_recency_sorts_by_created_at_and_falls_back_to_index_zero():
    # With created_at, oldest is first and latest is last.
    we = _act("WE", created_at=T1)
    cv = _act("CV", created_at=T3)
    cp = _act("CP", created_at=T2)
    assert [a.name for a in order_by_recency([we, cv, cp])] == ["WE", "CP", "CV"]

    # Without created_at, index 0 sits at the top (-1).
    assert [a.name for a in order_by_recency([_act("WE"), _act("RimWorld")])] == [
        "RimWorld",
        "WE",
    ]

    # Equal created_at breaks ties in favor of index 0 at the top (-1).
    assert [
        a.name
        for a in order_by_recency([_act("A", created_at=T1), _act("B", created_at=T1)])
    ] == ["B", "A"]

    # Missing created_at sorts older than present created_at.
    assert [
        a.name for a in order_by_recency([_act("WE"), _act("RimWorld", created_at=T2)])
    ] == ["WE", "RimWorld"]

    # Mixed naive (treated as UTC) and non-UTC offset (+02:00) datetimes sort in UTC.
    naive_11_utc = datetime(2026, 12, 3, 11, 0)  # 11:00 UTC
    plus2_12_30 = datetime(2026, 12, 3, 12, 30, tzinfo=timezone(timedelta(hours=2)))  # 10:30 UTC
    utc_12 = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)  # 12:00 UTC
    assert [
        a.name
        for a in order_by_recency(
            [
                _act("Naive11", created_at=naive_11_utc),
                _act("Plus2_1230", created_at=plus2_12_30),
                _act("UTC12", created_at=utc_12),
            ]
        )
    ] == ["Plus2_1230", "Naive11", "UTC12"]


def test_state_from_activities_pins_tracked_above_created_at_order():
    we = _act("WE", created_at=T1)
    cv = _act("CV", app_id="10000000000000002", created_at=T3)
    cp = _act("CP", app_id="10000000000000003", created_at=T2)

    # Pinning an older activity (cp at T2) moves it above newer cv (T3).
    pinned = state_from_activities([we, cv, cp], tracked=cp)
    assert pinned == UserPresenceState(
        active=("WE", "CV", "CP"),
        tracked_application_id="10000000000000003",
    )
    assert pinned.tracked == "CP"
    assert pinned.names == frozenset({"WE", "CV", "CP"})

    # tracked=None uses created_at recency order.
    unpinned = state_from_activities([we, cv, cp], tracked=None)
    assert unpinned == UserPresenceState(
        active=("WE", "CP", "CV"),
        tracked_application_id="10000000000000002",
    )

    # tracked not present in activities falls back to recency order.
    missing_tracked = state_from_activities(
        [we, cv, cp],
        tracked=_act("NotRunning", app_id="10000000000000009"),
    )
    assert missing_tracked == unpinned

    # Empty activities yields empty state.
    assert state_from_activities([], tracked=cp) == UserPresenceState(
        active=(),
        tracked_application_id=None,
    )


def test_case_1_same_set_duplicate_and_reorder_with_note_application_id():
    prev = UserPresenceState(active=("WE", "RimWorld"), tracked_application_id=None)

    # Reorder [RimWorld, WE] -> [WE, RimWorld] without app_id: no reconcile, no note.
    d1 = resolve_transition(prev, [_act("RimWorld"), _act("WE")], [_act("WE"), _act("RimWorld")])
    assert d1.reconcile is False
    assert d1.note_activity is None
    assert d1.next_state == prev

    # Same set where tracked activity gains an application_id: emits note_activity once.
    rw_with_id = _act("RimWorld", app_id="10000000000000000")
    d2 = resolve_transition(prev, [_act("WE"), _act("RimWorld")], [_act("WE"), rw_with_id])
    assert d2.reconcile is False
    assert d2.note_activity == rw_with_id
    assert d2.next_state.tracked_application_id == "10000000000000000"

    # Second guild with the same application_id: suppressed.
    d3 = resolve_transition(d2.next_state, [_act("WE"), _act("RimWorld")], [_act("WE"), rw_with_id])
    assert d3.reconcile is False
    assert d3.note_activity is None


def test_case_1b_lagging_unchanged_set_is_noop_when_seeded():
    # Stop already processed (prev is empty), lagging guild sends [Hades] -> [Hades].
    empty = UserPresenceState(active=(), tracked_application_id=None)
    d1 = resolve_transition(empty, [_act("Hades")], [_act("Hades", app_id="10000000000000000")])
    assert d1.reconcile is False
    assert d1.note_activity is None
    assert d1.next_state == empty

    # Shrink already processed (prev=('RimWorld',)), lagging guild sends reorder [WE, RimWorld] -> [RimWorld, WE].
    shrunk = UserPresenceState(active=("RimWorld",), tracked_application_id=None)
    d2 = resolve_transition(
        shrunk,
        [_act("WE"), _act("RimWorld")],
        [_act("RimWorld"), _act("WE")],
    )
    assert d2.reconcile is False
    assert d2.note_activity is None
    assert d2.next_state == shrunk


def test_case_2_stop_all_activities():
    prev = UserPresenceState(active=("RimWorld",), tracked_application_id="10000000000000000")
    d = resolve_transition(prev, [_act("RimWorld")], [])
    assert d.reconcile is True
    assert d.before_name == "RimWorld"
    assert d.after_activity is None
    assert d.next_state == UserPresenceState(active=(), tracked_application_id=None)


def test_unseeded_resolve_transition_seeds_from_before_and_notes_application_id():
    # First sighting (prev=None): seeds state from `before`, stops on empty `after`.
    d_stop = resolve_transition(
        None,
        [_act("WE", created_at=T1), _act("RimWorld", created_at=T2)],
        [],
    )
    assert d_stop.reconcile is True
    assert d_stop.before_name == "RimWorld"
    assert d_stop.after_activity is None
    assert d_stop.next_state == UserPresenceState(active=(), tracked_application_id=None)

    # First sighting same-set: was_unseeded=True emits note_activity even when before and after
    # already share the same application_id.
    rw = _act("RimWorld", app_id="10000000000000000")
    d_same = resolve_transition(None, [rw], [rw])
    assert d_same.reconcile is False
    assert d_same.note_activity == rw
    assert d_same.next_state == UserPresenceState(
        active=("RimWorld",),
        tracked_application_id="10000000000000000",
    )


def test_case_3_added_single_and_simultaneous_multi_add():
    # Adding RimWorld on top of WE promotes RimWorld above WE.
    we_state = UserPresenceState(active=("WE",), tracked_application_id=None)
    rw = _act("RimWorld", app_id="10000000000000001", created_at=T2)
    d1 = resolve_transition(we_state, [_act("WE")], [_act("WE", created_at=T1), rw])
    assert d1.reconcile is True
    assert d1.before_name == "WE"
    assert d1.after_activity == rw
    assert d1.next_state == UserPresenceState(
        active=("WE", "RimWorld"),
        tracked_application_id="10000000000000001",
    )

    # Seeded empty () -> [WE(T1), RimWorld(T2)] picks latest created_at (RimWorld).
    empty = UserPresenceState(active=(), tracked_application_id=None)
    d2 = resolve_transition(empty, [], [_act("WE", created_at=T1), rw])
    assert d2.reconcile is True
    assert d2.before_name is None
    assert d2.after_activity == rw
    assert d2.next_state == UserPresenceState(
        active=("WE", "RimWorld"),
        tracked_application_id="10000000000000001",
    )

    # Previously tracked activity exits while a new activity enters in the same update.
    prev = UserPresenceState(active=("WE", "Hades"), tracked_application_id="10000000000000005")
    celeste = _act("Celeste", app_id="10000000000000006", created_at=T3)
    d3 = resolve_transition(
        prev,
        [_act("WE"), _act("Hades")],
        [_act("WE"), celeste],
    )
    assert d3.reconcile is True
    assert d3.before_name == "Hades"
    assert d3.after_activity == celeste
    assert d3.next_state == UserPresenceState(
        active=("WE", "Celeste"),
        tracked_application_id="10000000000000006",
    )


def test_case_4_and_case_5_shrink_and_three_app_stack_fallback():
    stack = UserPresenceState(active=("WE", "CP", "CV"), tracked_application_id=None)

    # Case 4: background WE exits while CV stays -> no reconcile, shrinks to ('CP', 'CV').
    d4 = resolve_transition(stack, [_act("WE"), _act("CP"), _act("CV")], [_act("CP"), _act("CV")])
    assert d4.reconcile is False
    assert d4.note_activity is None
    assert d4.next_state == UserPresenceState(active=("CP", "CV"), tracked_application_id=None)

    # Case 4 with tracked gaining an application_id in the same shrink update -> emits note_activity.
    cv_with_id = _act("CV", app_id="10000000000000007")
    d4_note = resolve_transition(
        stack,
        [_act("WE"), _act("CP"), _act("CV")],
        [_act("CP"), cv_with_id],
    )
    assert d4_note.reconcile is False
    assert d4_note.note_activity == cv_with_id
    assert d4_note.next_state == UserPresenceState(
        active=("CP", "CV"),
        tracked_application_id="10000000000000007",
    )

    # Case 5: CV exits while [WE, CP] remain (WE at index 0!) -> falls back to CP, not WE.
    d5 = resolve_transition(stack, [_act("WE"), _act("CP"), _act("CV")], [_act("WE"), _act("CP")])
    assert d5.reconcile is True
    assert d5.before_name == "CV"
    assert d5.after_activity == _act("CP")
    assert d5.next_state == UserPresenceState(active=("WE", "CP"), tracked_application_id=None)


def test_reset_presence_tracker_works_outside_event_loop_and_bumps_generation():
    before = presence_tracker_generation()
    reset_presence_tracker()
    assert presence_tracker_generation() == before + 1


def test_weak_key_dictionary_isolates_event_loops_without_manual_reset():
    # Intentionally do NOT call reset_presence_tracker() between loops.
    async def write_state() -> None:
        set_presence_state("u-loop", UserPresenceState(active=("Hades",)))
        assert get_presence_state("u-loop") == UserPresenceState(active=("Hades",))

    async def read_state() -> UserPresenceState | None:
        return get_presence_state("u-loop")

    asyncio.run(write_state())
    assert asyncio.run(read_state()) is None


async def test_generation_guard_blocks_stale_writeback():
    gen = presence_tracker_generation()
    reset_presence_tracker()
    set_presence_state("u-gen", UserPresenceState(active=("Hades",)), expected_generation=gen)
    assert get_presence_state("u-gen") is None

    current = presence_tracker_generation()
    set_presence_state("u-gen", UserPresenceState(active=("Celeste",)), expected_generation=current)
    assert get_presence_state("u-gen") == UserPresenceState(active=("Celeste",))
    assert tracked_presence_user_ids() == ["u-gen"]
    clear_presence_state("u-gen")
    assert get_presence_state("u-gen") is None


async def test_match_ongoing_activity_returns_match_or_none(db):
    user = await make_user(db)
    we = await make_game(db, "Wallpaper Engine")
    rw = await make_game(db, "RimWorld")
    hades = await make_game(db, "Hades")
    await make_alias(db, we.id, "Wallpaper Engine")
    await make_alias(db, rw.id, "RimWorld")
    await make_alias(db, hades.id, "Hades")

    acts = [_act("Wallpaper Engine"), _act("RimWorld")]

    # No ONGOING row -> None.
    assert await match_ongoing_activity(db, user.discord_id, acts) is None

    # ONGOING = Hades (not in acts) -> None.
    stale = await make_session(
        db,
        user.discord_id,
        hades.id,
        start_time=dt(hours_ago=1),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    assert await match_ongoing_activity(db, user.discord_id, acts) is None

    # ONGOING = RimWorld -> returns RimWorld.
    stale.status = SessionStatus.COMPLETED
    stale.end_time = dt(hours_ago=0.5)
    await db.flush()
    await make_session(
        db,
        user.discord_id,
        rw.id,
        start_time=dt(hours_ago=0.3),
        status=SessionStatus.ONGOING,
        source=SessionSource.BOT,
    )
    assert await match_ongoing_activity(db, user.discord_id, acts) == _act("RimWorld")
