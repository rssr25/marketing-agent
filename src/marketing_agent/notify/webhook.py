"""Generic webhook notifier: POSTs every event as signed JSON, for chat tools or automations not built in
(Mattermost, Rocket.Chat, Discord bridges, Zapier, n8n, ...)."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from pydantic import BaseModel, Field

from marketing_agent.approvals import ApprovalLinks
from marketing_agent.channels.social.webhook import sign
from marketing_agent.http import make_client, request
from marketing_agent.notify import ItemSummary, Notifier, headline


class WebhookNotifierSettings(BaseModel):
    url: str
    secret: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    text_field: str | None = Field(
        default=None, description="Also put a one-line summary in this field (e.g. 'text' for Mattermost)"
    )


class WebhookNotifier(Notifier):
    Settings = WebhookNotifierSettings
    settings: WebhookNotifierSettings

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._client = make_client(timeout=20, headers=self.settings.headers)

    def _post(self, payload: dict[str, Any], summary: str) -> None:
        if self.settings.text_field:
            payload[self.settings.text_field] = summary
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.settings.secret:
            headers["X-Marketing-Agent-Signature"] = sign(self.settings.secret, body)
        request(
            self._client, "POST", self.settings.url, content=body, headers=headers, service="webhook notifier"
        )

    def item_event(self, event: str, item: ItemSummary, links: ApprovalLinks) -> None:
        summary = f"{headline(event, item)} — {links.review_url}"
        self._post({"event": event, "item": asdict(item), "links": asdict(links)}, summary)

    def message(self, event: str, title: str, body: str, url: str | None = None) -> None:
        self._post({"event": event, "title": title, "body": body, "url": url}, f"{title} {url or ''}".strip())
