from sqlalchemy import case, func
from sqlalchemy.sql.elements import ColumnElement

from app.models.session import GameSession, SessionStatus


def visible_session() -> list[ColumnElement[bool]]:
    """Filter clauses that hide soft-deleted and flicker sessions. Spread with * into .where().

    Do NOT use this in the bot's stitch-candidate lookup — that query intentionally
    selects flicker rows in order to reopen them.
    """
    return [GameSession.deleted_at.is_(None), GameSession.is_flicker.is_(False)]


def last_played_at():
    """When a session was last played: its end. A session still running has no end and counts as
    now. A closed session without an end (an ERROR one) falls back to its start."""
    return case(
        (GameSession.status == SessionStatus.ONGOING, func.now()),
        else_=func.coalesce(GameSession.end_time, GameSession.start_time),
    )
