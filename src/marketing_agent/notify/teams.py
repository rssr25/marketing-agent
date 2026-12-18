"""Microsoft Teams through a Workflows webhook ("When a Teams webhook request is received"). Messages are
Adaptive Cards whose buttons open the dashboard (review) or its confirmation page (approve/reject)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from marketing_agent.approvals import ApprovalLinks
from marketing_agent.http import make_client, request
from marketing_agent.notify import ItemSummary, Notifier, headline


class TeamsSettings(BaseModel):
    webhook_url: str


class TeamsNotifier(Notifier):
    Settings = TeamsSettings
    settings: TeamsSettings

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._client = make_client(timeout=20)

    def _send(self, body: list[dict[str, Any]], actions: list[dict[str, Any]]) -> None:
        card = {
            "type": "AdaptiveCard",
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": "1.4",
            "body": body,
            "actions": actions,
        }
        payload = {
            "type": "message",
            "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}],
        }
        request(self._client, "POST", self.settings.webhook_url, json=payload, service="teams")

    def item_event(self, event: str, item: ItemSummary, links: ApprovalLinks) -> None:
        body: list[dict[str, Any]] = [
            {
                "type": "TextBlock",
                "size": "Medium",
                "weight": "Bolder",
                "text": headline(event, item),
                "wrap": True,
            },
        ]
        if item.title:
            body.append({"type": "TextBlock", "weight": "Bolder", "text": item.title, "wrap": True})
        body.append({"type": "TextBlock", "text": item.preview[:3000], "wrap": True})
        facts = [{"title": "Why", "value": item.intent}, {"title": "Autonomy", "value": item.autonomy}]
        if item.approver:
            facts.append({"title": "Approver today", "value": item.approver})
        if item.warnings:
            facts.append({"title": "Warnings", "value": "; ".join(item.warnings)[:500]})
        if item.errors:
            facts.append({"title": "Problems", "value": "; ".join(item.errors)[:500]})
        body.append({"type": "FactSet", "facts": facts})
        actions: list[dict[str, Any]] = []
        if event == "pending_approval" and links.approve_url:
            actions.append({"type": "Action.OpenUrl", "title": "Approve…", "url": links.approve_url})
        if event == "pending_approval" and links.reject_url:
            actions.append({"type": "Action.OpenUrl", "title": "Reject…", "url": links.reject_url})
        actions.append({"type": "Action.OpenUrl", "title": "Open", "url": links.review_url})
        self._send(body, actions)

    def message(self, event: str, title: str, body: str, url: str | None = None) -> None:
        blocks = [
            {"type": "TextBlock", "size": "Medium", "weight": "Bolder", "text": title, "wrap": True},
            {"type": "TextBlock", "text": body[:4000], "wrap": True},
        ]
        actions = [{"type": "Action.OpenUrl", "title": "Open", "url": url}] if url else []
        self._send(blocks, actions)
