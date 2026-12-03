"""Ora corrente in UTC: unico punto da sostituire nei test che simulano il passare del tempo."""
from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

Orologio = Callable[[], datetime]


def adesso() -> datetime:
    return datetime.now(UTC)
