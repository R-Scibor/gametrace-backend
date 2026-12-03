"""In-process per-user presence tracker for multi-guild deduplication and multi-activity stability.

Sits between ``discord.py``'s per-guild ``on_presence_update`` fan-out and
``reconcile_user`` so duplicate guild deliveries and Discord activity-array
reorders never reach Postgres or corrupt active sessions.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.activity import PlayingActivity
from app.bot.session_manager import get_ongoing_session, resolve_alias

_MIN_UTC = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True)
class UserPresenceState:
    """Last committed playing activities in recency order; ``active[-1]`` is tracked."""

    active: tuple[str, ...]
    tracked_application_id: str | None = None

    @property
    def tracked(self) -> str | None:
        return self.active[-1] if self.active else None

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self.active)


@dataclass(frozen=True)
class PresenceDecision:
    reconcile: bool
    before_name: str | None
    after_activity: PlayingActivity | None
    next_state: UserPresenceState
    note_activity: PlayingActivity | None = None


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def order_by_recency(activities: Sequence[PlayingActivity]) -> list[PlayingActivity]:
    """Order activities from oldest (index 0) to most recent (index -1).

    Uses ``created_at`` ascending when at least one activity carries it (breaking
    ties in favor of lower Discord index), and falls back to reversed Discord
    order (so ``activities[0]`` lands at ``-1``) when no entry has ``created_at``.
    """
    items = list(activities)
    if not any(act.created_at is not None for act in items):
        return list(reversed(items))
    indexed = list(enumerate(items))
    indexed.sort(
        key=lambda pair: (
            pair[1].created_at is not None,
            _as_utc(pair[1].created_at) or _MIN_UTC,
            -pair[0],
        )
    )
    return [act for _, act in indexed]


def state_from_activities(
    activities: Sequence[PlayingActivity],
    *,
    tracked: PlayingActivity | None = None,
) -> UserPresenceState:
    """Build a recency-ordered state with ``tracked`` (if present) pinned at ``active[-1]``."""
    if not activities:
        return UserPresenceState(active=(), tracked_application_id=None)
    ordered = order_by_recency(activities)
    names = [act.name for act in ordered]
    if tracked is not None and tracked.name in names:
        names.remove(tracked.name)
        names.append(tracked.name)
        return UserPresenceState(
            active=tuple(names),
            tracked_application_id=tracked.application_id,
        )
    return UserPresenceState(
        active=tuple(names),
        tracked_application_id=ordered[-1].application_id,
    )


async def match_ongoing_activity(
    db: AsyncSession,
    user_id: str,
    activities: Sequence[PlayingActivity],
) -> PlayingActivity | None:
    """Return the first activity whose alias matches the user's live ONGOING game, or None."""
    if not activities:
        return None
    ongoing = await get_ongoing_session(db, user_id, populate_existing=True)
    if ongoing is None:
        return None
    for act in activities:
        game_id = await resolve_alias(db, act.name)
        if game_id is not None and game_id == ongoing.game_id:
            return act
    return None


def resolve_transition(
    prev: UserPresenceState | None,
    before: Sequence[PlayingActivity],
    after: Sequence[PlayingActivity],
) -> PresenceDecision:
    """Decide whether a Discord presence update requires ``reconcile_user``."""
    was_unseeded = prev is None
    base = state_from_activities(before) if prev is None else prev

    before_names = frozenset(act.name for act in before)
    after_by_name = {act.name: act for act in after}
    after_names = frozenset(after_by_name)
    added = [act for act in after if act.name not in base.names]
    surviving = tuple(name for name in base.active if name in after_names)

    def _note_if_needed(tracked_name: str | None) -> PlayingActivity | None:
        if tracked_name is None:
            return None
        act = after_by_name.get(tracked_name)
        if act is None or act.application_id is None:
            return None
        if was_unseeded or act.application_id != base.tracked_application_id:
            return act
        return None

    # Case 1: Same activity set (in-order duplicate guild delivery or reorder).
    if after_names == base.names:
        note = _note_if_needed(base.tracked)
        next_app_id = (
            note.application_id if note is not None else base.tracked_application_id
        )
        return PresenceDecision(
            reconcile=False,
            before_name=None,
            after_activity=None,
            next_state=UserPresenceState(base.active, next_app_id),
            note_activity=note,
        )

    # Case 1b: Lagging unchanged-set event from another guild carries no transition.
    if not was_unseeded and before_names == after_names:
        return PresenceDecision(
            reconcile=False,
            before_name=None,
            after_activity=None,
            next_state=base,
            note_activity=None,
        )

    # Case 2: All playing activities stopped.
    if not after_names:
        if base.tracked is None:
            return PresenceDecision(
                reconcile=False,
                before_name=None,
                after_activity=None,
                next_state=UserPresenceState((), None),
            )
        return PresenceDecision(
            reconcile=True,
            before_name=base.tracked,
            after_activity=None,
            next_state=UserPresenceState((), None),
        )

    # Case 3: One or more new activities entered the set.
    if added:
        ordered_added = order_by_recency(added)
        chosen = ordered_added[-1]
        next_active = surviving + tuple(act.name for act in ordered_added)
        return PresenceDecision(
            reconcile=True,
            before_name=base.tracked,
            after_activity=chosen,
            next_state=UserPresenceState(next_active, chosen.application_id),
        )

    # Case 4: Set shrunk, tracked activity is still running.
    if base.tracked in after_names:
        note = _note_if_needed(base.tracked)
        next_app_id = (
            note.application_id if note is not None else base.tracked_application_id
        )
        return PresenceDecision(
            reconcile=False,
            before_name=None,
            after_activity=None,
            next_state=UserPresenceState(surviving, next_app_id),
            note_activity=note,
        )

    # Case 5: Set shrunk, tracked activity exited while other activities remain.
    chosen = after_by_name[surviving[-1]]
    return PresenceDecision(
        reconcile=True,
        before_name=base.tracked,
        after_activity=chosen,
        next_state=UserPresenceState(surviving, chosen.application_id),
    )


_loop_states: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, UserPresenceState]
] = weakref.WeakKeyDictionary()
_generation: int = 0


def _current_states() -> dict[str, UserPresenceState]:
    loop = asyncio.get_running_loop()
    states = _loop_states.get(loop)
    if states is None:
        states = {}
        _loop_states[loop] = states
    return states


def presence_tracker_generation() -> int:
    """Monotonic counter bumped on every ``reset_presence_tracker()``."""
    return _generation


def get_presence_state(user_id: str) -> UserPresenceState | None:
    return _current_states().get(user_id)


def set_presence_state(
    user_id: str,
    state: UserPresenceState,
    *,
    expected_generation: int | None = None,
) -> None:
    if expected_generation is not None and expected_generation != _generation:
        return
    _current_states()[user_id] = state


def clear_presence_state(user_id: str) -> None:
    _current_states().pop(user_id, None)


def tracked_presence_user_ids() -> list[str]:
    return list(_current_states().keys())


def reset_presence_tracker() -> None:
    """Clear all loop state and bump generation. Safe outside any running event loop."""
    global _generation
    _loop_states.clear()
    _generation += 1
