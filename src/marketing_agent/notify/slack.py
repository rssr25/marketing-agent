"""Slack. With a bot token, approval requests carry Approve/Reject buttons that act in place (configure the
app's Interactivity URL as ``<public_base_url>/webhooks/slack``). With only an incoming-webhook URL, the
buttons open the dashboard's confirmation page instead."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, model_validator

from marketing_agent.approvals import ApprovalLinks
from marketing_agent.http import make_client, request
from marketing_agent.notify import ItemSummary, Notifier, headline


class SlackSettings(BaseModel):
    bot_token: str | None = None
    channel: str | None = None
    webhook_url: str | None = None
    signing_secret: str | None = None

    @model_validator(mode="after")
    def _mode(self) -> SlackSettings:
        if not (self.bot_token and self.channel) and not self.webhook_url:
            raise ValueError("set bot_token + channel, or webhook_url")
        return self


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class SlackNotifier(Notifier):
    Settings = SlackSettings
    settings: SlackSettings

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        headers = {"Authorization": f"Bearer {self.settings.bot_token}"} if self.settings.bot_token else {}
        self._client = make_client(timeout=20, headers=headers)

    @property
    def interactive(self) -> bool:
        return bool(self.settings.bot_token and self.settings.signing_secret)

    def _post(self, text: str, blocks: list[dict[str, Any]]) -> None:
        if self.settings.bot_token and self.settings.channel:
            response = request(
                self._client,
                "POST",
                "https://slack.com/api/chat.postMessage",
                json={
                    "channel": self.settings.channel,
                    "text": text,
                    "blocks": blocks,
                    "unfurl_links": False,
                },
                service="slack",
            ).json()
            if not response.get("ok"):
                raise RuntimeError(f"slack: {response.get('error')}")
        else:
            request(
                self._client,
                "POST",
                str(self.settings.webhook_url),
                json={"text": text, "blocks": blocks},
                service="slack",
            )

    def item_event(self, event: str, item: ItemSummary, links: ApprovalLinks) -> None:
        title = headline(event, item)
        blocks: list[dict[str, Any]] = [
            {"type": "header", "text": {"type": "plain_text", "text": _truncate(title, 150)}},
        ]
        if item.title:
            blocks.append(
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*{_truncate(item.title, 300)}*"}}
            )
        blocks.append(
            {"type": "section", "text": {"type": "plain_text", "text": _truncate(item.preview, 2800)}}
        )
        context = [f"Why: {item.intent}", f"Autonomy: {item.autonomy}"]
        if item.approver:
            context.append(f"Approver today: {item.approver}")
        if item.warnings:
            context.append("Warnings: " + "; ".join(item.warnings)[:500])
        if item.errors:
            context.append("Problems: " + "; ".join(item.errors)[:500])
        blocks.append(
            {"type": "context", "elements": [{"type": "mrkdwn", "text": _truncate(c, 2000)} for c in context]}
        )
        actions: list[dict[str, Any]] = []
        if event == "pending_approval" and links.approve_url and links.reject_url:
            if self.interactive:
                actions += [
                    {
                        "type": "button",
                        "action_id": "ma_approve",
                        "style": "primary",
                        "text": {"type": "plain_text", "text": "Approve"},
                        "value": links.approve_url.rsplit("/", 1)[-1],
                    },
                    {
                        "type": "button",
                        "action_id": "ma_reject",
                        "style": "danger",
                        "text": {"type": "plain_text", "text": "Reject"},
                        "value": links.reject_url.rsplit("/", 1)[-1],
                    },
                ]
            else:
                actions.append(
                    {
                        "type": "button",
                        "style": "primary",
                        "text": {"type": "plain_text", "text": "Approve…"},
                        "url": links.approve_url,
                    }
                )
        actions.append(
            {"type": "button", "text": {"type": "plain_text", "text": "Open"}, "url": links.review_url}
        )
        if item.external_url and item.external_url.startswith("http"):
            actions.append(
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "View post"},
                    "url": item.external_url,
                }
            )
        blocks.append({"type": "actions", "elements": actions})
        self._post(title, blocks)

    def message(self, event: str, title: str, body: str, url: str | None = None) -> None:
        blocks: list[dict[str, Any]] = [
            {"type": "header", "text": {"type": "plain_text", "text": _truncate(title, 150)}},
            {"type": "section", "text": {"type": "mrkdwn", "text": _truncate(body, 2900)}},
        ]
        if url:
            blocks.append(
                {
                    "type": "actions",
                    "elements": [
                        {"type": "button", "text": {"type": "plain_text", "text": "Open"}, "url": url}
                    ],
                }
            )
        self._post(title, blocks)
