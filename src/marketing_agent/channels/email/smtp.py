"""Any SMTP server: your own mail server, Microsoft 365, Google Workspace, Amazon SES, Postmark, Mailgun,
or a provider's SMTP relay.

Recipients come from the ``contacts`` table (import them with ``marketing-agent contacts import``). Only
contacts with a recorded consent and no unsubscribe are mailed. Each message carries a personal one-click
unsubscribe link (RFC 8058) served by the dashboard at ``/unsubscribe/<token>``. A per-recipient delivery
log means a retried campaign never mails the same person twice.

Statistics: only the number of messages the server accepted (from the delivery log). An SMTP server does not
report opens, clicks or bounces back; sign-ups through the tagged links still count per campaign.
"""

from __future__ import annotations

import contextlib
import smtplib
import ssl
import time
import uuid
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from pydantic import Field
from sqlalchemy import func, select

from marketing_agent.channels.base import EmailChannel
from marketing_agent.channels.email import SenderSettings, test_subject
from marketing_agent.config import AudienceConfig
from marketing_agent.db import ContactRow, DeliveryRow, utcnow
from marketing_agent.errors import PermanentAdapterError, TransientAdapterError
from marketing_agent.models import EmailStats, PublishResult
from marketing_agent.rendering import RenderedEmail

PLACEHOLDER = "{{unsubscribe_url}}"


class SMTPSettings(SenderSettings):
    host: str
    port: int = 587
    username: str | None = None
    password: str | None = None
    security: str = Field(default="starttls", pattern="^(starttls|ssl|none)$")
    max_per_minute: int = Field(default=60, ge=1)
    list_id_header: str | None = Field(default=None, description="Value for the List-Id header")


class SMTPChannel(EmailChannel):
    Settings = SMTPSettings
    settings: SMTPSettings

    def unsubscribe_placeholder(self, language: str) -> str:
        return PLACEHOLDER

    # ------------------------------------------------------------------ smtp

    def _connect(self) -> smtplib.SMTP:
        s = self.settings
        try:
            if s.security == "ssl":
                server: smtplib.SMTP = smtplib.SMTP_SSL(
                    s.host, s.port, timeout=s.timeout_seconds, context=ssl.create_default_context()
                )
            else:
                server = smtplib.SMTP(s.host, s.port, timeout=s.timeout_seconds)
                if s.security == "starttls":
                    server.starttls(context=ssl.create_default_context())
            if s.username:
                server.login(s.username, s.password or "")
            return server
        except smtplib.SMTPAuthenticationError as exc:
            raise PermanentAdapterError(f"smtp: authentication failed for {s.username}") from exc
        except (OSError, smtplib.SMTPException) as exc:
            raise TransientAdapterError(f"smtp: cannot connect to {s.host}:{s.port}: {exc}") from exc

    def _message(
        self, email: RenderedEmail, to: str, unsubscribe_url: str | None, subject: str
    ) -> EmailMessage:
        s = self.settings
        msg = EmailMessage()
        msg["From"] = formataddr((s.sender_name, s.sender_email))
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=s.sender_email.split("@")[-1])
        if s.reply_to:
            msg["Reply-To"] = s.reply_to
        if s.list_id_header:
            msg["List-Id"] = s.list_id_header
        text, html = email.text, email.html
        if unsubscribe_url:
            msg["List-Unsubscribe"] = f"<{unsubscribe_url}>"
            msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
            text = text.replace(PLACEHOLDER, unsubscribe_url)
            html = html.replace(PLACEHOLDER, unsubscribe_url)
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        return msg

    # ------------------------------------------------------------------ interface

    def send_campaign(
        self, email: RenderedEmail, *, audience_key: str, audience: AudienceConfig, item_id: str
    ) -> PublishResult:
        db = self.ctx.db
        if db is None:
            raise PermanentAdapterError("smtp channel needs database access for contacts")
        base = self.ctx.cfg.project.public_base_url
        with db.session() as session:
            already = set(
                session.scalars(select(DeliveryRow.contact_id).where(DeliveryRow.item_id == item_id))
            )
            contacts = [
                (c.id, c.email, c.unsubscribe_token)
                for c in session.scalars(
                    select(ContactRow).where(
                        ContactRow.audience == audience_key,
                        ContactRow.consent_at.is_not(None),
                        ContactRow.unsubscribed_at.is_(None),
                    )
                )
                if c.id not in already
            ]
        if not contacts and not already:
            raise PermanentAdapterError(
                f"audience {audience_key!r} has no contacts with recorded consent; import them first"
            )
        interval = 60.0 / self.settings.max_per_minute
        sent = 0
        server = self._connect()
        try:
            for contact_id, address, token in contacts:
                message = self._message(email, address, f"{base}/unsubscribe/{token}", email.subject)
                try:
                    server.send_message(message)
                except smtplib.SMTPRecipientsRefused:
                    continue
                except (OSError, smtplib.SMTPException) as exc:
                    raise TransientAdapterError(
                        f"smtp: sending stopped after {sent} message(s): {exc}; "
                        "a retry resumes where it stopped"
                    ) from exc
                with db.session() as session:
                    session.add(DeliveryRow(item_id=item_id, contact_id=contact_id, sent_at=utcnow()))
                sent += 1
                time.sleep(interval)
        finally:
            with contextlib.suppress(OSError, smtplib.SMTPException):
                server.quit()
        return PublishResult(
            external_id=f"smtp-{uuid.uuid4().hex[:12]}",
            details={"sent": sent, "previously_sent": len(already)},
        )

    def send_test(self, email: RenderedEmail, recipients: list[str]) -> None:
        preview = f"{self.ctx.cfg.project.public_base_url}/unsubscribe/preview"
        server = self._connect()
        try:
            for address in recipients:
                server.send_message(self._message(email, address, preview, test_subject(email.subject)))
        except (OSError, smtplib.SMTPException) as exc:
            raise TransientAdapterError(f"smtp: test send failed: {exc}") from exc
        finally:
            with contextlib.suppress(OSError, smtplib.SMTPException):
                server.quit()

    def campaign_stats(self, external_id: str, *, item_id: str, sent_at: datetime) -> EmailStats | None:
        db = self.ctx.db
        if db is None:
            raise PermanentAdapterError("smtp channel needs database access for its delivery log")
        with db.session() as session:
            sent = session.scalar(
                select(func.count()).select_from(DeliveryRow).where(DeliveryRow.item_id == item_id)
            )
        return EmailStats(sent=int(sent or 0))

    def check(self) -> list[str]:
        try:
            server = self._connect()
            server.noop()
            server.quit()
        except Exception as exc:
            return [str(exc)]
        return []
