"""Playing activities from a Discord member."""

from dataclasses import dataclass
from datetime import UTC, datetime

import discord

_MIN_APPLICATION_ID = 10**16


@dataclass(frozen=True)
class PlayingActivity:
    name: str
    application_id: str | None = None
    started_at: datetime | None = None
    created_at: datetime | None = None


def usable_application_id(value: object) -> str | None:
    """Decimal string for a Discord snowflake. Anything smaller, including 1, is null.

    ``bool`` is an ``int``. It is rejected before the numeric check.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < _MIN_APPLICATION_ID:
        return None
    return str(value)


def utc_datetime(value: object) -> datetime | None:
    """Return ``value`` as a timezone-aware UTC datetime, or None if not a datetime."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def playing_activities(member: discord.Member) -> list[PlayingActivity]:
    """All playing activities in Discord order, deduplicated by exact name (first-seen wins)."""
    seen: set[str] = set()
    found: list[PlayingActivity] = []
    for activity in member.activities:
        if isinstance(activity, discord.Game) and activity.name:
            app_id: str | None = None
        elif (
            isinstance(activity, discord.Activity)
            and activity.type == discord.ActivityType.playing
            and activity.name
        ):
            app_id = usable_application_id(getattr(activity, "application_id", None))
        else:
            continue

        name = activity.name
        if name in seen:
            continue
        seen.add(name)
        start = getattr(activity, "start", None)
        started_at = start if isinstance(start, datetime) else None
        created_at = utc_datetime(getattr(activity, "created_at", None))
        found.append(
            PlayingActivity(
                name=name,
                application_id=app_id,
                started_at=started_at,
                created_at=created_at,
            )
        )
    return found


def playing_activity(member: discord.Member) -> tuple[str, str | None] | None:
    """First playing activity as ``(name, application_id)``, or None.

    A ``discord.Game`` has no application id. The id is not a second key.
    """
    activities = playing_activities(member)
    if not activities:
        return None
    first = activities[0]
    return first.name, first.application_id


def playing_started_at(member: discord.Member) -> datetime | None:
    """When Discord says the first playing activity started (``timestamps.start``), or None."""
    activities = playing_activities(member)
    if not activities:
        return None
    return activities[0].started_at
