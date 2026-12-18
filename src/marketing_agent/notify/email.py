"""Email notifications over SMTP. Recipients can be fixed addresses, the day's approver from the rota, or
both. Links open the dashboard; approving still needs a click on the confirmation page."""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Any

from pydantic import BaseModel, Field

from marketing_agent.approvals import ApprovalLinks
from marketing_agent.notify import ItemSummary, Notifier, headline


class EmailNotifierSettings(BaseModel):
    host: str
    port: int = 587
    username: str | None = None
    password: str | None = None
    security: str = Field(default="starttls", pattern="^(starttls|ssl|none)$")
    sender_email: str
    sender_name: str = "marketing-agent"
    recipients: list[str] = Field(default_factory=list)
    include_rota_approver: bool = True
    timeout_seconds: float = 30.0


class EmailNotifier(Notifier):
    Settings = EmailNotifierSettings
    settings: EmailNotifierSettings

    def _send(self, to: list[str], subject: str, text: str) -> None:
        if not to:
            return
        s = self.settings
        msg = EmailMessage()
        msg["From"] = formataddr((s.sender_name, s.sender_email))
        msg["To"] = ", ".join(sorted(set(to)))
        msg["Subject"] = subject
        msg["Date"] = formatdate()
        msg["Message-ID"] = make_msgid(domain=s.sender_email.split("@")[-1])
        msg.set_content(text)
        if s.security == "ssl":
            server: smtplib.SMTP = smtplib.SMTP_SSL(
                s.host, s.port, timeout=s.timeout_seconds, context=ssl.create_default_context()
            )
        else:
            server = smtplib.SMTP(s.host, s.port, timeout=s.timeout_seconds)
            if s.security == "starttls":
                server.starttls(context=ssl.create_default_context())
        try:
            if s.username:
                server.login(s.username, s.password or "")
            server.send_message(msg)
        finally:
            server.quit()

    def _recipients(self, approver: str | None) -> list[str]:
        to = list(self.settings.recipients)
        if self.settings.include_rota_approver and approver:
            to.append(approver)
        return to

    def item_event(self, event: str, item: ItemSummary, links: ApprovalLinks) -> None:
        lines: list[Any] = [headline(event, item), ""]
        if item.title:
            lines += [item.title, ""]
        lines += [item.preview, "", f"Why: {item.intent}", f"Autonomy: {item.autonomy}"]
        if item.warnings:
            lines.append("Warnings: " + "; ".join(item.warnings))
        if item.errors:
            lines.append("Problems: " + "; ".join(item.errors))
        lines += ["", f"Open: {links.review_url}"]
        if event == "pending_approval" and links.approve_url:
            lines.append(f"Approve (opens a confirmation page): {links.approve_url}")
        if event == "pending_approval" and links.reject_url:
            lines.append(f"Reject: {links.reject_url}")
        self._send(self._recipients(item.approver), headline(event, item), "\n".join(str(x) for x in lines))

    def message(self, event: str, title: str, body: str, url: str | None = None) -> None:
        text = body + (f"\n\nOpen: {url}" if url else "")
        self._send(list(self.settings.recipients), title, text)
