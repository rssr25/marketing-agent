"""Dry-run email channel: writes each campaign as an .eml file to ``<data_dir>/outbox`` instead of sending."""

from __future__ import annotations

from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from pathlib import Path

from pydantic import BaseModel

from marketing_agent.channels.base import EmailChannel
from marketing_agent.channels.email import test_subject
from marketing_agent.config import AudienceConfig
from marketing_agent.models import PublishResult
from marketing_agent.rendering import RenderedEmail


class ConsoleEmailSettings(BaseModel):
    sender_name: str = "marketing-agent (dry run)"
    sender_email: str = "dry-run@example.invalid"
    outbox: str | None = None


class ConsoleEmailChannel(EmailChannel):
    Settings = ConsoleEmailSettings
    settings: ConsoleEmailSettings

    def unsubscribe_placeholder(self, language: str) -> str:
        return "https://example.invalid/unsubscribe"

    def _write(self, email: RenderedEmail, to: str, subject: str, stem: str) -> str:
        if self.settings.outbox:
            outbox = self.ctx.cfg.resolve(Path(self.settings.outbox))
        else:
            outbox = self.ctx.data_dir / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        msg = EmailMessage()
        msg["From"] = formataddr((self.settings.sender_name, self.settings.sender_email))
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = formatdate()
        msg.set_content(email.text)
        msg.add_alternative(email.html, subtype="html")
        path = outbox / f"{stem}.eml"
        path.write_bytes(bytes(msg))
        return str(path)

    def send_campaign(
        self, email: RenderedEmail, *, audience_key: str, audience: AudienceConfig, item_id: str
    ) -> PublishResult:
        path = self._write(email, f"audience:{audience_key}", email.subject, f"{self.name}-{item_id}")
        return PublishResult(external_id=item_id, url=f"file://{path}", details={"path": path})

    def send_test(self, email: RenderedEmail, recipients: list[str]) -> None:
        self._write(email, ", ".join(recipients), test_subject(email.subject), f"{self.name}-test-{_stamp()}")


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
