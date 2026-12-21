"""Twilio SendGrid Marketing Campaigns (Single Sends). Test copies go through the v3 Mail Send API."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import model_validator

from marketing_agent.channels.base import EmailChannel
from marketing_agent.channels.email import SenderSettings, count, test_subject
from marketing_agent.config import AudienceConfig
from marketing_agent.errors import PermanentAdapterError
from marketing_agent.http import make_client, request
from marketing_agent.models import EmailStats, PublishResult
from marketing_agent.rendering import RenderedEmail


class SendGridSettings(SenderSettings):
    api_key: str
    sender_id: int
    suppression_group_id: int | None = None
    custom_unsubscribe_url: str | None = None
    base_url: str = "https://api.sendgrid.com"

    @model_validator(mode="after")
    def _unsubscribe(self) -> SendGridSettings:
        if not (self.suppression_group_id or self.custom_unsubscribe_url):
            raise ValueError("set suppression_group_id or custom_unsubscribe_url")
        return self


class SendGridChannel(EmailChannel):
    Settings = SendGridSettings
    settings: SendGridSettings

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        s = self.settings
        self._client = make_client(
            timeout=s.timeout_seconds, headers={"Authorization": f"Bearer {s.api_key}"}
        )
        self._base = s.base_url.rstrip("/")

    def unsubscribe_placeholder(self, language: str) -> str:
        return "{{{unsubscribe}}}"

    def send_campaign(
        self, email: RenderedEmail, *, audience_key: str, audience: AudienceConfig, item_id: str
    ) -> PublishResult:
        if audience.segment_id:
            send_to: dict[str, Any] = {"segment_ids": [audience.segment_id]}
        elif audience.list_id:
            send_to = {"list_ids": [audience.list_id]}
        else:
            raise PermanentAdapterError(f"sendgrid audience {audience_key!r} needs list_id or segment_id")
        email_config: dict[str, Any] = {
            "subject": email.subject,
            "html_content": email.html,
            "plain_content": email.text,
            "generate_plain_content": False,
            "sender_id": self.settings.sender_id,
        }
        if self.settings.suppression_group_id:
            email_config["suppression_group_id"] = self.settings.suppression_group_id
        else:
            email_config["custom_unsubscribe_url"] = self.settings.custom_unsubscribe_url
        body = {
            "name": f"{email.subject[:90]} [{item_id[:8]}]",
            "send_to": send_to,
            "email_config": email_config,
        }
        created = request(
            self._client, "POST", f"{self._base}/v3/marketing/singlesends", json=body, service="sendgrid"
        ).json()
        single_send_id = created.get("id")
        if not single_send_id:
            raise PermanentAdapterError(f"sendgrid: no id in response {created!r}")
        request(
            self._client,
            "PUT",
            f"{self._base}/v3/marketing/singlesends/{single_send_id}/schedule",
            json={"send_at": "now"},
            retries=0,
            service="sendgrid",
        )
        return PublishResult(external_id=str(single_send_id))

    def campaign_stats(self, external_id: str, *, item_id: str, sent_at: datetime) -> EmailStats | None:
        today = self.ctx.clock.now().astimezone(UTC).date()
        start = min(sent_at.astimezone(UTC).date(), today)
        data = request(
            self._client,
            "GET",
            f"{self._base}/v3/marketing/stats/singlesends/{external_id}",
            params={
                "aggregated_by": "total",
                "start_date": start.isoformat(),
                "end_date": today.isoformat(),
                "timezone": "UTC",
            },
            service="sendgrid",
        ).json()
        rows = data.get("results") if isinstance(data, dict) else None
        overall = [
            r
            for r in rows or []
            if isinstance(r, dict)
            and r.get("ab_variation", "all") == "all"
            and r.get("ab_phase", "all") == "all"
        ]
        if len(overall) != 1 or not isinstance(overall[0].get("stats"), dict):
            raise PermanentAdapterError(f"sendgrid: no overall statistics for single send {external_id}")
        stats = overall[0]["stats"]
        return EmailStats(
            sent=count(stats.get("requests")),
            delivered=count(stats.get("delivered")),
            opens=count(stats.get("unique_opens")),
            clicks=count(stats.get("unique_clicks")),
            unsubscribes=count(stats.get("unsubscribes")),
            bounces=count(stats.get("bounces")),
            complaints=count(stats.get("spam_reports")),
        )

    def send_test(self, email: RenderedEmail, recipients: list[str]) -> None:
        body: dict[str, Any] = {
            "personalizations": [{"to": [{"email": r} for r in recipients]}],
            "from": {"email": self.settings.sender_email, "name": self.settings.sender_name},
            "subject": test_subject(email.subject),
            "content": [
                {"type": "text/plain", "value": email.text},
                {"type": "text/html", "value": email.html},
            ],
        }
        if self.settings.reply_to:
            body["reply_to"] = {"email": self.settings.reply_to}
        request(self._client, "POST", f"{self._base}/v3/mail/send", json=body, service="sendgrid")

    def check(self) -> list[str]:
        try:
            request(
                self._client,
                "GET",
                f"{self._base}/v3/marketing/lists",
                params={"page_size": 1},
                service="sendgrid",
            )
        except Exception as exc:
            return [str(exc)]
        return []

    def close(self) -> None:
        self._client.close()
