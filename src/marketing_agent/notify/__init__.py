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
from marketing_agent.models import ActionKind

log = logging.getLogger(__name__)

EVENTS = ("pending_approval", "needs_attention", "published", "failed", "report", "vetoable")


@dataclass
class ItemSummary:
    """A message as a notification shows it. ``what`` and ``why`` are in the dashboard's words; kind, channel,
    audience and autonomy are for automations that read the webhook."""

    id: str
    what: str
    kind: str
    channel: str
    audience: str | None
    language: str
    when_local: str
    autonomy: str
    title: str
    preview: str
    why: str
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    approver: str | None = None  # the address of who decides today
    decides: str = ""  # their name
    needs: str = "help"  # what a message that cannot go out like this waits for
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
    """'LinkedIn post needs an OK (Tue 2 Mar 2027, 10:00)'."""
    template = (
        item.kind == ActionKind.RETENTION_MESSAGE.value
    )  # the product sends it whenever someone qualifies
    standing = {
        "pending_approval": "needs an OK",
        "needs_attention": f"needs {item.needs}",
        "published": "is with your product now" if template else "is out",
        "failed": "did not reach your product" if template else "did not go out",
        "vetoable": "goes out by itself unless someone stops it",
    }
    return f"{item.what} {standing.get(event, event)}" + ("" if template else f" ({item.when_local})")


def remarks(event: str, item: ItemSummary) -> list[tuple[str, str]]:
    """What a person should know before they decide, each with a label. Nothing once it is out."""
    if event == "published":
        return []
    stop = "It cannot go out like this" if event == "needs_attention" else "What went wrong"
    lines = [
        ("Why", item.why),
        (stop, " ".join(item.errors)),
        ("Look at this first", " ".join(item.warnings)),
        ("Decides today", item.decides),
    ]
    return [(label, text) for label, text in lines if text]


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
