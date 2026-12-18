"""Email providers."""

from __future__ import annotations

from pydantic import BaseModel, Field


class SenderSettings(BaseModel):
    sender_name: str
    sender_email: str
    reply_to: str | None = None
    timeout_seconds: float = Field(default=30.0, gt=0)


def test_subject(subject: str) -> str:
    return subject if subject.startswith("[TEST]") else f"[TEST] {subject}"
