"""Brevo (formerly Sendinblue) email campaigns; test copies go through the transactional SMTP API."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from marketing_agent.channels.base import EmailChannel
from marketing_agent.channels.email import SenderSettings, count, count_sum, test_subject
from marketing_agent.config import AudienceConfig
from marketing_agent.errors import PermanentAdapterError
from marketing_agent.http import make_client, request
from marketing_agent.models import EmailStats, PublishResult
from marketing_agent.rendering import RenderedEmail


class BrevoSettings(SenderSettings):
    api_key: str
    base_url: str = "https://api.brevo.com"


class BrevoChannel(EmailChannel):
    Settings = BrevoSettings
    settings: BrevoSettings

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        s = self.settings
        self._client = make_client(
            timeout=s.timeout_seconds, headers={"api-key": s.api_key, "accept": "application/json"}
        )
        self._base = s.base_url.rstrip("/")

    def unsubscribe_placeholder(self, language: str) -> str:
        return "{{ unsubscribe }}"

    def send_campaign(
        self, email: RenderedEmail, *, audience_key: str, audience: AudienceConfig, item_id: str
    ) -> PublishResult:
        if audience.segment_id:
            recipients: dict[str, Any] = {"segmentIds": [int(audience.segment_id)]}
        elif audience.list_id:
            recipients = {"listIds": [int(audience.list_id)]}
        else:
            raise PermanentAdapterError(f"brevo audience {audience_key!r} needs list_id or segment_id")
        body: dict[str, Any] = {
            "name": f"{email.subject[:90]} [{item_id[:8]}]",
            "subject": email.subject,
            "sender": {"name": self.settings.sender_name, "email": self.settings.sender_email},
            "htmlContent": email.html,
            "recipients": recipients,
        }
        if email.preheader:
            body["previewText"] = email.preheader
        if self.settings.reply_to:
            body["replyTo"] = self.settings.reply_to
        created = request(
            self._client, "POST", f"{self._base}/v3/emailCampaigns", json=body, service="brevo"
        ).json()
        campaign_id = created.get("id")
        if not campaign_id:
            raise PermanentAdapterError(f"brevo: no id in response {created!r}")
        request(
            self._client,
            "POST",
            f"{self._base}/v3/emailCampaigns/{campaign_id}/sendNow",
            retries=0,
            service="brevo",
        )
        return PublishResult(external_id=str(campaign_id))

    def campaign_stats(self, external_id: str, *, item_id: str, sent_at: datetime) -> EmailStats | None:
        data = request(
            self._client,
            "GET",
            f"{self._base}/v3/emailCampaigns/{external_id}",
            params={"statistics": "globalStats", "excludeHtmlContent": "true"},
            service="brevo",
        ).json()
        statistics = data.get("statistics") if isinstance(data, dict) else None
        if not isinstance(statistics, dict):
            raise PermanentAdapterError(f"brevo: no statistics for campaign {external_id}")
        totals = statistics.get("globalStats")
        if not isinstance(totals, dict) or all(v is None for v in totals.values()):
            # Older accounts answer with per-list numbers only; our campaigns go to one list or segment.
            per_list = [s for s in statistics.get("campaignStats") or [] if isinstance(s, dict)]
            keys = {k for s in per_list for k in s if k != "listId"}
            totals = {k: count_sum(*(s.get(k) for s in per_list)) for k in keys}
        return EmailStats(
            sent=count(totals.get("sent")),
            delivered=count(totals.get("delivered")),
            opens=count(totals.get("uniqueViews")),
            clicks=count(totals.get("uniqueClicks")),
            unsubscribes=count(totals.get("unsubscriptions")),
            bounces=count_sum(totals.get("hardBounces"), totals.get("softBounces")),
            complaints=count(totals.get("complaints")),
        )

    def send_test(self, email: RenderedEmail, recipients: list[str]) -> None:
        body = {
            "sender": {"name": self.settings.sender_name, "email": self.settings.sender_email},
            "to": [{"email": r} for r in recipients],
            "subject": test_subject(email.subject),
            "htmlContent": email.html,
            "textContent": email.text,
        }
        request(self._client, "POST", f"{self._base}/v3/smtp/email", json=body, service="brevo")

    def check(self) -> list[str]:
        try:
            request(self._client, "GET", f"{self._base}/v3/account", service="brevo")
        except Exception as exc:
            return [str(exc)]
        return []

    def close(self) -> None:
        self._client.close()
