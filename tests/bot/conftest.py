"""Shared fixtures for tests/bot/."""

import pytest

from app.bot.presence_tracker import reset_presence_tracker


@pytest.fixture(autouse=True)
def _reset_bot_presence_tracker():
    reset_presence_tracker()
    yield
    reset_presence_tracker()
