"""Notifiers tell people that something needs them (an approval, a failure) or that something happened
(published, weekly report). The dashboard stays the source of truth; notifiers carry links into it."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar

from pydantic import BaseModel

from marketing_agent.approvals import ApprovalLinks
from marketing_agent.channels.base import AdapterContext
from marketing_agent.config import AppConfig, NotifierConfig

log = logging.getLogger(__name__)

EVENTS = ("pending_approval", "needs_attention", "published", "failed", "report", "vetoable")


@dataclass
class ItemSummary:
    id: str
    kind: str
    channel: str
    audience: str | None
    language: str
    when_local: str
    autonomy: str
    title: str
    preview: str
    intent: str
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    approver: str | None = None
    external_url: str | None = None


class Notifier(ABC):
    Settings: ClassVar[type[BaseModel]]

    def __init__(self, name: str, settings: Any, conf: NotifierConfig, ctx: AdapterContext) -> None:
        self.name = name
        self.settings = settings
        self.conf = conf
        self.ctx = ctx

    def wants(self, event: str) -> bool:
        return event in self.conf.events

    @abstractmethod
    def item_event(self, event: str, item: ItemSummary, links: ApprovalLinks) -> None:
        """Called for pending_approval, needs_attention, published, failed and vetoable."""

    @abstractmethod
    def message(self, event: str, title: str, body: str, url: str | None = None) -> None:
        """Free-form message, e.g. the weekly report summary."""


def headline(event: str, item: ItemSummary) -> str:
    labels = {
        "pending_approval": "Needs your approval",
        "needs_attention": "Needs attention",
        "published": "Published",
        "failed": "Publishing failed",
        "vetoable": "Goes out automatically unless stopped",
    }
    where = item.channel + (f" / {item.audience}" if item.audience else "")
    if item.kind == "retention_message":  # a template: the product sends it whenever someone qualifies
        labels.update(published="Handed to the product", failed="Handing to the product failed")
        return f"{labels.get(event, event)}: retention message template on {where}"
    return f"{labels.get(event, event)}: {item.kind.replace('_', ' ')} on {where} ({item.when_local})"


def build_notifiers(cfg: AppConfig, ctx: AdapterContext) -> list[Notifier]:
    from marketing_agent.registry import adapter_class, parse_settings

    result: list[Notifier] = []
    for name, conf in cfg.approvals.notifiers.items():
        if not conf.enabled:
            continue
        cls = adapter_class("notifier", conf.type)
        settings = parse_settings(cls, conf.settings, f"approvals.notifiers.{name}.settings")
        result.append(cls(name, settings, conf, ctx))
    return result


class NotificationHub:
    """Fans events out to every interested notifier. A failing notifier never breaks the pipeline."""

    def __init__(self, notifiers: list[Notifier]) -> None:
        self.notifiers = notifiers

    def item_event(self, event: str, item: ItemSummary, links: ApprovalLinks) -> None:
        for notifier in self.notifiers:
            if not notifier.wants(event):
                continue
            try:
                notifier.item_event(event, item, links)
            except Exception:
                log.exception("notifier %s failed on %s for item %s", notifier.name, event, item.id)

    def message(self, event: str, title: str, body: str, url: str | None = None) -> None:
        for notifier in self.notifiers:
            if not notifier.wants(event):
                continue
            try:
                notifier.message(event, title, body, url)
            except Exception:
                log.exception("notifier %s failed on %s", notifier.name, event)
