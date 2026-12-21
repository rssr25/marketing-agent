"""Mailchimp Marketing API v3. Test copies use Mailchimp's own test send on a temporary campaign, so the
approver sees exactly what Mailchimp renders."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import model_validator

from marketing_agent.channels.base import EmailChannel
from marketing_agent.channels.email import SenderSettings, count, count_sum
from marketing_agent.config import AudienceConfig
from marketing_agent.errors import PermanentAdapterError
from marketing_agent.http import make_client, request
from marketing_agent.models import EmailStats, PublishResult
from marketing_agent.rendering import RenderedEmail


class MailchimpSettings(SenderSettings):
    api_key: str
    server_prefix: str | None = None
    base_url: str | None = None

    @model_validator(mode="after")
    def _prefix(self) -> MailchimpSettings:
        if not self.server_prefix and "-" in self.api_key:
            self.server_prefix = self.api_key.rsplit("-", 1)[1]
        if not self.server_prefix and not self.base_url:
            raise ValueError("cannot derive the data center; set server_prefix (e.g. us21)")
        return self


class MailchimpChannel(EmailChannel):
    Settings = MailchimpSettings
    settings: MailchimpSettings

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        s = self.settings
        self._base = (s.base_url or f"https://{s.server_prefix}.api.mailchimp.com").rstrip("/") + "/3.0"
        self._client = make_client(timeout=s.timeout_seconds, auth=("marketing-agent", s.api_key))

    def unsubscribe_placeholder(self, language: str) -> str:
        return "*|UNSUB|*"

    def _create(self, email: RenderedEmail, audience: AudienceConfig, title: str) -> str:
        if not audience.list_id:
            raise PermanentAdapterError("mailchimp audience needs list_id (the audience id)")
        recipients: dict[str, Any] = {"list_id": audience.list_id}
        if audience.segment_id:
            recipients["segment_opts"] = {"saved_segment_id": int(audience.segment_id)}
        settings: dict[str, Any] = {
            "subject_line": email.subject,
            "title": title,
            "from_name": self.settings.sender_name,
            "reply_to": self.settings.reply_to or self.settings.sender_email,
        }
        if email.preheader:
            settings["preview_text"] = email.preheader
        created = request(
            self._client,
            "POST",
            f"{self._base}/campaigns",
            json={"type": "regular", "recipients": recipients, "settings": settings},
            service="mailchimp",
        ).json()
        campaign_id = created.get("id")
        if not campaign_id:
            raise PermanentAdapterError(f"mailchimp: no id in response {created!r}")
        request(
            self._client,
            "PUT",
            f"{self._base}/campaigns/{campaign_id}/content",
            json={"html": email.html, "plain_text": email.text},
            service="mailchimp",
        )
        return str(campaign_id)

    def send_campaign(
        self, email: RenderedEmail, *, audience_key: str, audience: AudienceConfig, item_id: str
    ) -> PublishResult:
        campaign_id = self._create(email, audience, f"{email.subject[:90]} [{item_id[:8]}]")
        request(
            self._client,
            "POST",
            f"{self._base}/campaigns/{campaign_id}/actions/send",
            retries=0,
            service="mailchimp",
        )
        return PublishResult(external_id=campaign_id)

    def campaign_stats(self, external_id: str, *, item_id: str, sent_at: datetime) -> EmailStats | None:
        report = request(
            self._client, "GET", f"{self._base}/reports/{external_id}", service="mailchimp"
        ).json()
        if not isinstance(report, dict):
            raise PermanentAdapterError(f"mailchimp: unexpected report for campaign {external_id}")

        def part(name: str) -> dict[str, Any]:
            value = report.get(name)
            return value if isinstance(value, dict) else {}

        return EmailStats(
            sent=count(report.get("emails_sent")),
            delivered=None,  # Mailchimp does not report it
            opens=count(part("opens").get("unique_opens")),
            clicks=count(part("clicks").get("unique_subscriber_clicks")),  # people, not clicks per link
            unsubscribes=count(report.get("unsubscribed")),
            bounces=count_sum(part("bounces").get("hard_bounces"), part("bounces").get("soft_bounces")),
            complaints=count(report.get("abuse_reports")),
        )

    def send_test(self, email: RenderedEmail, recipients: list[str]) -> None:
        audience = next(iter(self.channel.audiences.values()), None)
        if audience is None:
            raise PermanentAdapterError("mailchimp test sends need at least one audience on the channel")
        # Mailchimp prefixes the subject of test sends itself.
        campaign_id = self._create(email, audience, f"TEST {email.subject[:80]}")
        try:
            request(
                self._client,
                "POST",
                f"{self._base}/campaigns/{campaign_id}/actions/test",
                json={"test_emails": recipients, "send_type": "html"},
                service="mailchimp",
            )
        finally:
            request(self._client, "DELETE", f"{self._base}/campaigns/{campaign_id}", service="mailchimp")

    def check(self) -> list[str]:
        try:
            request(self._client, "GET", f"{self._base}/ping", service="mailchimp")
        except Exception as exc:
            return [str(exc)]
        return []

    def close(self) -> None:
        self._client.close()
