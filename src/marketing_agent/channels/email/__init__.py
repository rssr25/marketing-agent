"""Email providers."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SenderSettings(BaseModel):
    sender_name: str
    sender_email: str
    reply_to: str | None = None
    timeout_seconds: float = Field(default=30.0, gt=0)


def count(value: Any) -> int | None:
    """A count from a provider's statistics: an int (or a numeric string), else None for "not reported"."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def count_sum(*values: Any) -> int | None:
    """The sum of the counts that were reported, or None if none was."""
    counts = [c for c in map(count, values) if c is not None]
    return sum(counts) if counts else None


def test_subject(subject: str) -> str:
    return subject if subject.startswith("[TEST]") else f"[TEST] {subject}"
