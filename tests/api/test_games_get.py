from datetime import UTC, datetime, timedelta

from app.models.session import SessionStatus
from tests.factories import dt, make_game, make_pref, make_session, make_user

URL = "/api/v1/games/{}"


async def test_returns_game_shape_and_playtime(authed_client, db, user):
    game = await make_game(db, primary_name="Hollow Knight")
    s1 = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, s1, s1 + timedelta(seconds=3600))
    s2 = datetime(2026, 3, 5, 20, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, s2, s2 + timedelta(seconds=1800))

    resp = await authed_client.get(URL.format(game.id))

    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == game.id
    assert data["primary_name"] == "Hollow Knight"
    assert data["total_seconds"] == 5400
    # last_played is counted from the session end, matching the library card
    assert data["last_played"].startswith("2026-03-05")
    assert data["is_ignored"] is False
    assert data["is_accepted"] is None
    # response carries the full list-item contract
    assert "cover_source" in data
    assert "enrichment_status" in data


async def test_ignored_game_still_resolves_by_id(authed_client, db, user):
    game = await make_game(db)
    s = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, s, s + timedelta(seconds=300))
    await make_pref(db, user.discord_id, game.id, is_ignored=True)

    resp = await authed_client.get(URL.format(game.id))

    assert resp.status_code == 200
    data = resp.json()
    assert data["is_ignored"] is True
    assert data["total_seconds"] == 300


async def test_unknown_game_returns_404(authed_client, db, user):
    resp = await authed_client.get(URL.format(999999))
    assert resp.status_code == 404


async def test_game_with_no_visible_sessions_returns_404(authed_client, db, user):
    # Game exists but caller's only session is soft-deleted
    game = await make_game(db)
    s = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    await make_session(
        db, user.discord_id, game.id, s, s + timedelta(seconds=300),
        deleted_at=datetime.now(UTC),
    )
    resp = await authed_client.get(URL.format(game.id))
    assert resp.status_code == 404


async def test_other_users_game_not_accessible(authed_client, db, user):
    game = await make_game(db)
    other = await make_user(db, discord_id="222222222222222222", username="other")
    s = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    await make_session(db, other.discord_id, game.id, s, s + timedelta(seconds=300))

    resp = await authed_client.get(URL.format(game.id))
    # Caller has no sessions for this game → 404
    assert resp.status_code == 404


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def test_last_played_is_the_session_end_and_matches_stats(authed_client, db, user):
    # A session that starts on one day and ends after midnight: last played is the end.
    game = await make_game(db, primary_name="Night Owl")
    start = datetime(2026, 3, 5, 21, 28, tzinfo=UTC)
    end = datetime(2026, 3, 5, 23, 25, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, start, end)

    card = (await authed_client.get(URL.format(game.id))).json()
    stats = (await authed_client.get(f"/api/v1/games/{game.id}/stats")).json()
    listed = (await authed_client.get("/api/v1/games")).json()["items"]
    row = next(g for g in listed if g["id"] == game.id)

    assert _parse(card["last_played"]) == end
    assert _parse(stats["last_played"]) == end
    assert _parse(row["last_played"]) == end


async def test_last_played_of_a_running_session_is_now(authed_client, db, user):
    game = await make_game(db, primary_name="Live")
    await make_session(
        db, user.discord_id, game.id, dt(hours_ago=3), None, status=SessionStatus.ONGOING
    )
    before = datetime.now(UTC)
    card = (await authed_client.get(URL.format(game.id))).json()
    stats = (await authed_client.get(f"/api/v1/games/{game.id}/stats")).json()
    after = datetime.now(UTC)

    for value in (card["last_played"], stats["last_played"]):
        assert before - timedelta(seconds=5) <= _parse(value) <= after + timedelta(seconds=5)


async def test_last_played_of_an_error_session_without_end_is_its_start(authed_client, db, user):
    game = await make_game(db, primary_name="Broken")
    start = datetime(2026, 3, 5, 21, 28, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, start, None, status=SessionStatus.ERROR)

    card = (await authed_client.get(URL.format(game.id))).json()
    assert _parse(card["last_played"]) == start


async def test_last_played_ignores_a_newer_error_session_like_the_stats_endpoint(authed_client, db, user):
    # The stats endpoint leaves ERROR sessions out. The library card and the game must agree
    # with it, otherwise the two screens can name different days.
    game = await make_game(db, primary_name="Agree")
    good_start = datetime(2026, 3, 5, 20, 0, tzinfo=UTC)
    good_end = datetime(2026, 3, 5, 21, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, good_start, good_end)
    err_start = datetime(2026, 3, 8, 20, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, err_start, None, status=SessionStatus.ERROR)

    card = (await authed_client.get(URL.format(game.id))).json()
    stats = (await authed_client.get(f"/api/v1/games/{game.id}/stats")).json()
    listed = (await authed_client.get("/api/v1/games")).json()["items"]
    row = next(g for g in listed if g["id"] == game.id)

    assert _parse(stats["last_played"]) == good_end
    assert _parse(card["last_played"]) == good_end
    assert _parse(row["last_played"]) == good_end


async def test_last_played_of_a_game_with_only_error_sessions_falls_back_to_them(authed_client, db, user):
    game = await make_game(db, primary_name="OnlyBroken")
    start = datetime(2026, 3, 5, 21, 28, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, start, None, status=SessionStatus.ERROR)

    listed = (await authed_client.get("/api/v1/games")).json()["items"]
    row = next(g for g in listed if g["id"] == game.id)
    assert _parse(row["last_played"]) == start


async def test_last_played_ignores_a_newer_error_session_that_has_an_end(authed_client, db, user):
    # A running session that turns ERROR can still get an end. It stays an ERROR session, so
    # it is left out while the game has a non-ERROR session.
    game = await make_game(db, primary_name="ErrorWithEnd")
    good_start = datetime(2026, 3, 5, 20, 0, tzinfo=UTC)
    good_end = datetime(2026, 3, 5, 21, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, good_start, good_end)
    err_start = datetime(2026, 3, 8, 20, 0, tzinfo=UTC)
    err_end = datetime(2026, 3, 8, 22, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, err_start, err_end, status=SessionStatus.ERROR)

    card = (await authed_client.get(URL.format(game.id))).json()
    stats = (await authed_client.get(f"/api/v1/games/{game.id}/stats")).json()
    listed = (await authed_client.get("/api/v1/games")).json()["items"]
    row = next(g for g in listed if g["id"] == game.id)

    assert _parse(card["last_played"]) == good_end
    assert _parse(stats["last_played"]) == good_end
    assert _parse(row["last_played"]) == good_end


async def test_last_played_of_only_error_sessions_with_an_end_is_that_end(authed_client, db, user):
    # All sessions ERROR: the library card falls back to them and uses the end.
    game = await make_game(db, primary_name="OnlyErrorWithEnd")
    start = datetime(2026, 3, 8, 20, 0, tzinfo=UTC)
    end = datetime(2026, 3, 8, 22, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, start, end, status=SessionStatus.ERROR)

    card = (await authed_client.get(URL.format(game.id))).json()
    assert _parse(card["last_played"]) == end


async def test_last_played_ignores_newer_flicker_and_soft_deleted_rows(authed_client, db, user):
    game = await make_game(db, primary_name="Noise")
    good_start = datetime(2026, 3, 5, 20, 0, tzinfo=UTC)
    good_end = datetime(2026, 3, 5, 21, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, good_start, good_end)
    f = datetime(2026, 3, 8, 20, 0, tzinfo=UTC)
    await make_session(db, user.discord_id, game.id, f, f + timedelta(seconds=30), is_flicker=True)
    d = datetime(2026, 3, 9, 20, 0, tzinfo=UTC)
    await make_session(
        db, user.discord_id, game.id, d, d + timedelta(hours=1), deleted_at=datetime.now(UTC)
    )

    card = (await authed_client.get(URL.format(game.id))).json()
    stats = (await authed_client.get(f"/api/v1/games/{game.id}/stats")).json()
    listed = (await authed_client.get("/api/v1/games")).json()["items"]
    row = next(g for g in listed if g["id"] == game.id)

    assert _parse(card["last_played"]) == good_end
    assert _parse(stats["last_played"]) == good_end
    assert _parse(row["last_played"]) == good_end
