"""Writes notifications to the log. Useful for local runs and as a fallback."""

from __future__ import annotations

import logging

from pydantic import BaseModel

from marketing_agent.approvals import ApprovalLinks
from marketing_agent.notify import ItemSummary, Notifier, headline

log = logging.getLogger("marketing_agent.notifications")


class ConsoleNotifierSettings(BaseModel):
    pass


class ConsoleNotifier(Notifier):
    Settings = ConsoleNotifierSettings

    def item_event(self, event: str, item: ItemSummary, links: ApprovalLinks) -> None:
        log.info("%s | %s", headline(event, item), links.review_url)

    def message(self, event: str, title: str, body: str, url: str | None = None) -> None:
        log.info("%s | %s%s", title, body[:500], f" | {url}" if url else "")
