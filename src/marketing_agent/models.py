"""Domain types shared by agents, adapters and the web layer."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class ActionKind(StrEnum):
    EMAIL_CAMPAIGN = "email_campaign"
    SOCIAL_POST = "social_post"
    OUTREACH = "outreach"
    REPORT = "report"
    RETENTION_MESSAGE = "retention_message"


class ItemStatus(StrEnum):
    PLANNED = "planned"
    CHECK_FAILED = "check_failed"
    PENDING_APPROVAL = "pending_approval"
    SCHEDULED = "scheduled"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    HANDED_OFF = "handed_off"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    FAILED = "failed"
    NEEDS_ATTENTION = "needs_attention"


# How a message stands, as the end of a sentence: "this message is ...".
STATUS_WORDS: dict[ItemStatus, str] = {
    ItemStatus.PLANNED: "still to be written",
    ItemStatus.CHECK_FAILED: "still with the writer",
    ItemStatus.PENDING_APPROVAL: "waiting for an OK",
    ItemStatus.SCHEDULED: "approved and waiting for its time",
    ItemStatus.PUBLISHING: "going out right now",
    ItemStatus.PUBLISHED: "already sent",
    ItemStatus.HANDED_OFF: "already with the person who sends it",
    ItemStatus.REJECTED: "already rejected",
    ItemStatus.CANCELLED: "called off",
    ItemStatus.FAILED: "not sent: sending it failed",
    ItemStatus.NEEDS_ATTENTION: "waiting for someone's help",
}

ACTIVE_STATUSES = {
    ItemStatus.PLANNED,
    ItemStatus.CHECK_FAILED,
    ItemStatus.PENDING_APPROVAL,
    ItemStatus.SCHEDULED,
    ItemStatus.PUBLISHING,
}
# Items that cannot go out until a person helps. They keep their place in the plan meanwhile.
TROUBLE_STATUSES = {ItemStatus.FAILED, ItemStatus.NEEDS_ATTENTION}
# Items that may still go out.
OPEN_STATUSES = ACTIVE_STATUSES | TROUBLE_STATUSES
# Items the writer still has to draft.
WAITING_FOR_DRAFT = {ItemStatus.PLANNED, ItemStatus.CHECK_FAILED}
# Items that went out: sent, or taken by the person who sends them. ``published_at`` says when.
SENT_STATUSES = {ItemStatus.PUBLISHED, ItemStatus.HANDED_OFF}
# Items that count against caps and cooldowns: they will go out, or already did.
COMMITTED_STATUSES = {ItemStatus.SCHEDULED, ItemStatus.PUBLISHING} | SENT_STATUSES


class Autonomy(StrEnum):
    """How much an action may do without a person. Ordered from most to least autonomous."""

    AUTO = "auto"
    AUTO_WITH_VETO = "auto_with_veto"
    ONE_TAP = "one_tap"
    DRAFT_ONLY = "draft_only"

    @property
    def rank(self) -> int:
        return list(Autonomy).index(self)

    @classmethod
    def most_restrictive(cls, *levels: Autonomy) -> Autonomy:
        return max(levels, key=lambda lvl: lvl.rank)


# Hard ceilings that configuration cannot loosen.
MAX_AUTONOMY: dict[ActionKind, Autonomy] = {
    ActionKind.EMAIL_CAMPAIGN: Autonomy.ONE_TAP,
    ActionKind.OUTREACH: Autonomy.DRAFT_ONLY,
    ActionKind.SOCIAL_POST: Autonomy.AUTO,
    ActionKind.REPORT: Autonomy.AUTO,
    # A template goes to the product, which sends it to everyone who qualifies, again and again.
    ActionKind.RETENTION_MESSAGE: Autonomy.ONE_TAP,
}

# Kinds that are not sent at a set time: they go out as soon as they are approved.
TIMELESS_KINDS = frozenset({ActionKind.RETENTION_MESSAGE})


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class Brief(BaseModel):
    intent: str
    angle: str = ""
    reason: str = ""
    cta_link: str | None = None
    source: Literal["planner", "moment", "trigger", "manual", "retention"] = "planner"
    ref: str | None = None
    notes: str = ""
    asked: list[str] = Field(
        default_factory=list, description="What people asked the writer to change, oldest first"
    )
    template: dict[str, Any] | None = Field(
        default=None, description="For a retention message: the program and message it belongs to"
    )


class MediaRef(BaseModel):
    url: str
    alt: str = ""
    asset_id: str | None = None
    ai_generated: bool = False


# Fields added after approvals were first stored: left out of the hash while empty, so that content
# approved before they existed keeps its hash.
_HASHED_WHEN_SET = ("headline", "cta_label", "cta_url", "sign_off", "footer_note")


class Content(BaseModel):
    """What gets published. ``body`` is Markdown for email and outreach, plain text for social posts.

    An email also has a headline, one call to action (a button with ``cta_label``, leading to ``cta_url``),
    a ``sign_off`` below it, and a ``footer_note``: why the person gets it. The layout around them is code
    (``rendering``), so no model writes HTML."""

    subject: str | None = None
    preheader: str | None = None
    headline: str | None = None
    body: str
    cta_label: str | None = None
    cta_url: str | None = None
    sign_off: str | None = None
    footer_note: str | None = None
    hashtags: list[str] = Field(default_factory=list)
    media: list[MediaRef] = Field(default_factory=list)
    recipient: str | None = None
    picture_idea: str | None = Field(
        default=None, description="What a picture for it could show: a note to the team, never published"
    )

    def canonical_hash(self) -> str:
        data = self.model_dump(mode="json", exclude={"picture_idea"})
        for key in _HASHED_WHEN_SET:
            if data[key] is None:
                del data[key]
        payload = json.dumps(data, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def social_text(self) -> str:
        text = self.body.strip()
        missing = [h for h in self.hashtags if h and f"#{h.lstrip('#')}".lower() not in text.lower()]
        if missing:
            text += "\n\n" + " ".join(f"#{h.lstrip('#')}" for h in missing)
        return text


class Issue(BaseModel):
    code: str
    severity: Severity
    message: str
    source: Literal["rules", "llm"] = "rules"
    fixable: bool = Field(
        default=True, description="False when no rewrite can fix it: a person has to change the setup first"
    )


class CheckReport(BaseModel):
    issues: list[Issue] = Field(default_factory=list)
    checked_at: datetime | None = None
    content_hash: str | None = None

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.ERROR]

    @property
    def blocking(self) -> list[Issue]:
        """What the rules found: a dead link, a wrong weekday. It holds for certain, so nobody can wave it
        through."""
        return [i for i in self.errors if i.source == "rules"]

    @property
    def doubts(self) -> list[Issue]:
        """What the model objects to when it reads the text. It can be mistaken, so a person decides."""
        return [i for i in self.errors if i.source == "llm"]

    @property
    def lacks_a_picture(self) -> bool:
        """Whether nothing but a missing picture keeps it from going out."""
        return {i.code for i in self.blocking} == {"media_required"}

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == Severity.WARNING]

    @property
    def passed(self) -> bool:
        return not self.errors

    @property
    def needs_a_reader(self) -> bool:
        """Whether it must not go out without a person's OK, whatever its autonomy: the model objects to
        something, or could not read it."""
        return bool(self.doubts) or any(i.code == "review_unavailable" for i in self.issues)


@dataclass
class PublishResult:
    external_id: str | None = None
    url: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class SignalPoint:
    metric: str
    day: Any  # datetime.date
    value: float
    dims: dict[str, str] = field(default_factory=dict)


EMAIL_STAT_FIELDS = ("sent", "delivered", "opens", "clicks", "unsubscribes", "bounces", "complaints")


@dataclass
class EmailStats:
    """Lifetime totals of one sent campaign, as the provider reports them; None where it reports nothing.

    ``opens`` and ``clicks`` count people (unique), not events. Opens are a rough number: many mail apps load
    images for privacy reasons, which looks like an open.
    """

    sent: int | None = None
    delivered: int | None = None
    opens: int | None = None
    clicks: int | None = None
    unsubscribes: int | None = None
    bounces: int | None = None
    complaints: int | None = None

    def metrics(self) -> dict[str, int]:
        """Signal metrics, named ``email_<field>``, for the numbers the provider reported."""
        return {
            f"email_{name}": int(value)
            for name in EMAIL_STAT_FIELDS
            if (value := getattr(self, name)) is not None
        }
