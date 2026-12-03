from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import MagicMock

import discord

from app.bot.activity import (
    PlayingActivity,
    playing_activities,
    playing_activity,
    playing_started_at,
    usable_application_id,
)


def _member_with(*activities) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.activities = list(activities)
    return member


def test_small_bool_and_missing_ids_are_null():
    assert usable_application_id(1) is None
    assert usable_application_id(10**16 - 1) is None
    assert usable_application_id(True) is None
    assert usable_application_id(False) is None
    assert usable_application_id(None) is None
    assert usable_application_id("1314682894106497096") is None


def test_snowflake_is_stored_as_a_decimal_string():
    assert usable_application_id(10**16) == "10000000000000000"
    assert usable_application_id(1314682894106497096) == "1314682894106497096"


def test_discord_game_has_no_application_id():
    member = _member_with(discord.Game(name="Minecraft"))
    assert playing_activity(member) == ("Minecraft", None)


def test_playing_activity_reads_the_first_playing_activity():
    snowflake = 10**16
    member = _member_with(
        discord.Activity(type=discord.ActivityType.listening, name="Spotify"),
        discord.Activity(
            type=discord.ActivityType.playing,
            name="Hades",
            application_id=snowflake,
        ),
    )
    assert playing_activity(member) == ("Hades", str(snowflake))


def test_a_game_before_an_activity_wins_and_stores_nothing():
    member = _member_with(
        discord.Game(name="Hades"),
        discord.Activity(
            type=discord.ActivityType.playing,
            name="Hades",
            application_id=10**16,
        ),
    )
    assert playing_activity(member) == ("Hades", None)


def test_no_playing_activity_returns_none():
    member = _member_with(
        discord.Activity(type=discord.ActivityType.listening, name="Spotify"),
    )
    assert playing_activity(member) is None


def test_playing_activities_empty_and_non_playing():
    member = _member_with(
        discord.Activity(type=discord.ActivityType.listening, name="Spotify"),
        discord.Streaming(name="Twitch", url="https://twitch.tv/x"),
        discord.CustomActivity(name="AFK"),
    )
    assert playing_activities(member) == []


def test_playing_activities_extracts_game_and_activity_with_created_at_and_start():
    start_ts = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)
    created_ms = int(datetime(2026, 12, 3, 17, 55, tzinfo=UTC).timestamp() * 1000)
    game = discord.Game(
        name="Wallpaper Engine",
        timestamps={"start": int(start_ts.timestamp() * 1000)},
        created_at=created_ms,
    )
    rich = discord.Activity(
        type=discord.ActivityType.playing,
        name="RimWorld",
        application_id=10**16,
        timestamps={"start": int(start_ts.timestamp() * 1000)},
        created_at=created_ms + 60_000,
    )
    member = _member_with(
        discord.Activity(type=discord.ActivityType.listening, name="Spotify"),
        game,
        rich,
    )

    acts = playing_activities(member)
    assert acts == [
        PlayingActivity(
            name="Wallpaper Engine",
            application_id=None,
            started_at=start_ts,
            created_at=datetime(2026, 12, 3, 17, 55, tzinfo=UTC),
        ),
        PlayingActivity(
            name="RimWorld",
            application_id="10000000000000000",
            started_at=start_ts,
            created_at=datetime(2026, 12, 3, 17, 56, tzinfo=UTC),
        ),
    ]
    assert playing_started_at(member) == start_ts


def test_playing_activities_normalizes_naive_and_offset_created_at_to_utc():
    naive = datetime(2026, 12, 3, 12, 0)
    plus_two = datetime(2026, 12, 3, 14, 0, tzinfo=timezone(timedelta(hours=2)))
    g1 = MagicMock(spec=discord.Game)
    g1.name = "A"
    g1.start = None
    g1.created_at = naive
    g2 = MagicMock(spec=discord.Game)
    g2.name = "B"
    g2.start = None
    g2.created_at = plus_two

    acts = playing_activities(_member_with(g1, g2))
    assert acts[0].created_at == datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
    assert acts[1].created_at == datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def test_playing_activities_first_seen_wins_on_duplicate_name():
    member = _member_with(
        discord.Game(name="Hades"),
        discord.Activity(
            type=discord.ActivityType.playing,
            name="Hades",
            application_id=10**16,
        ),
        discord.Activity(
            type=discord.ActivityType.playing,
            name="Celeste",
            application_id=10**16 + 1,
        ),
    )

    acts = playing_activities(member)
    assert [a.name for a in acts] == ["Hades", "Celeste"]
    assert acts[0].application_id is None
    assert acts[1].application_id == "10000000000000001"
