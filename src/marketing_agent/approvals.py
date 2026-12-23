"""Human approval.

An approval is bound to the SHA-256 of the exact content that was reviewed. If anyone (person or agent)
changes the content afterwards, the approval no longer matches and the publisher refuses to send it.

Links in Slack, Teams and email carry short-lived HMAC-signed tokens. Following a link only opens a
confirmation page; the decision itself needs a POST, so link scanners that pre-fetch URLs cannot approve.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from marketing_agent import audit
from marketing_agent.clock import Clock, ensure_utc
from marketing_agent.config import WEEKDAYS, AppConfig
from marketing_agent.db import ItemRow
from marketing_agent.errors import ApprovalError
from marketing_agent.models import (
    STATUS_WORDS,
    TIMELESS_KINDS,
    WAITING_FOR_DRAFT,
    ActionKind,
    Autonomy,
    CheckReport,
    Content,
    ItemStatus,
)
from marketing_agent.policy import ON_TIME, PolicyEngine
from marketing_agent.repository import content_of, content_values, get_item, report_of, transition

Purpose = Literal["approve", "reject"]
SYSTEM_APPROVERS = ("policy:auto", "policy:auto_with_veto")
# The columns that hold an approval, emptied whenever one no longer counts.
_NO_APPROVAL: dict[str, Any] = {
    "approved_by": None,
    "approved_at": None,
    "approved_hash": None,
    "veto_deadline": None,
    "published_at": None,
}
_CHANGED = "it changed in the meantime; look at it again"


def _standing(item: ItemRow) -> str:
    return f"this message is {STATUS_WORDS[ItemStatus(item.status)]}"


def _undecided(item: ItemRow) -> ItemStatus:
    """Where a message stands while nobody has decided on it."""
    if item.content is None:
        return ItemStatus.PLANNED
    report = report_of(item)
    return ItemStatus.NEEDS_ATTENTION if report and report.blocking else ItemStatus.PENDING_APPROVAL


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class Signer:
    def __init__(self, secret: str) -> None:
        self._key = hashlib.sha256(b"marketing-agent/approval-links/" + secret.encode("utf-8")).digest()

    def sign(self, data: dict[str, Any], *, ttl: timedelta, now: datetime) -> str:
        payload = dict(data, exp=int((ensure_utc(now) + ttl).timestamp()))
        body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        sig = _b64(hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest())
        return f"{body}.{sig}"

    def verify(self, token: str, *, now: datetime) -> dict[str, Any]:
        try:
            body, sig = token.split(".", 1)
        except ValueError as exc:
            raise ApprovalError("malformed link") from exc
        expected = _b64(hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            raise ApprovalError("this link is not valid")
        try:
            payload: dict[str, Any] = json.loads(_unb64(body))
        except (ValueError, json.JSONDecodeError) as exc:
            raise ApprovalError("malformed link") from exc
        if int(payload.get("exp", 0)) < int(ensure_utc(now).timestamp()):
            raise ApprovalError("this link has expired; open the item in the dashboard instead")
        return payload


@dataclass
class ApprovalLinks:
    review_url: str
    approve_url: str | None
    reject_url: str | None


class ApprovalService:
    def __init__(self, cfg: AppConfig, policy: PolicyEngine, clock: Clock) -> None:
        self.cfg = cfg
        self.policy = policy
        self.clock = clock
        self.signer = Signer(cfg.project.secret_key)
        self.tz = ZoneInfo(cfg.project.timezone)

    # ------------------------------------------------------------------ people

    def approver_for(self, when: datetime) -> str | None:
        weekday = WEEKDAYS[ensure_utc(when).astimezone(self.tz).weekday()]
        return self.cfg.approvals.rota.get(weekday)

    def can_decide(self, actor: str) -> bool:
        if self.cfg.auth.mode == "none":
            return True
        user = self.cfg.auth.user(actor)
        return user is not None and user.role in ("approver", "admin")

    def _require_decider(self, actor: str) -> None:
        if not self.can_decide(actor):
            raise ApprovalError(f"{actor} may look at messages, not decide on them")

    # ------------------------------------------------------------------ links

    def token(self, item: ItemRow, purpose: Purpose, approver: str | None) -> str:
        return self.signer.sign(
            {"p": purpose, "i": item.id, "h": item.content_hash, "u": approver},
            ttl=timedelta(hours=self.cfg.approvals.link_ttl_hours),
            now=self.clock.now(),
        )

    def links(self, item: ItemRow, approver: str | None = None) -> ApprovalLinks:
        """Approval links. Pass ``approver`` only for links delivered privately to that person; links without
        an approver require the person who follows them to be signed in."""
        base = self.cfg.project.public_base_url
        review = f"{base}/items/{item.id}"
        if item.status != ItemStatus.PENDING_APPROVAL.value:
            return ApprovalLinks(review_url=review, approve_url=None, reject_url=None)
        return ApprovalLinks(
            review_url=review,
            approve_url=f"{base}/decide/{self.token(item, 'approve', approver)}",
            reject_url=f"{base}/decide/{self.token(item, 'reject', approver)}",
        )

    def read_token(self, token: str) -> dict[str, Any]:
        return self.signer.verify(token, now=self.clock.now())

    # ------------------------------------------------------------------ transitions

    def submit(self, session: Session, item: ItemRow) -> ItemStatus:
        """A checked item enters the approval stage according to its autonomy level. One that somebody has to
        read first waits for an OK even if its kind goes out without one."""
        now = self.clock.now()
        level = Autonomy(item.autonomy)
        report = report_of(item)
        if level in (Autonomy.AUTO, Autonomy.AUTO_WITH_VETO) and report and report.needs_a_reader:
            level = Autonomy.ONE_TAP
        if level == Autonomy.AUTO:
            target, values = (
                ItemStatus.SCHEDULED,
                {
                    "approved_by": "policy:auto",
                    "approved_at": now,
                    "approved_hash": item.content_hash,
                    "scheduled_for": max(item.scheduled_for, now),
                },
            )
        elif level == Autonomy.AUTO_WITH_VETO:
            deadline = now + timedelta(minutes=self.cfg.policy.veto_window_minutes)
            target, values = (
                ItemStatus.SCHEDULED,
                {
                    "approved_by": "policy:auto_with_veto",
                    "approved_at": now,
                    "approved_hash": item.content_hash,
                    "veto_deadline": deadline,
                    "scheduled_for": max(item.scheduled_for, deadline),
                },
            )
        else:
            target, values = ItemStatus.PENDING_APPROVAL, {}
        if not transition(session, item.id, WAITING_FOR_DRAFT, target, **values):
            raise ApprovalError(f"message {item.id} is no longer waiting to be submitted")
        audit.record(session, "agent", "item.submitted", item.id, autonomy=level.value, status=target.value)
        return target

    def approve(self, session: Session, item_id: str, actor: str, content_hash: str) -> ItemStatus:
        self._require_decider(actor)
        item = get_item(session, item_id)
        if item.status != ItemStatus.PENDING_APPROVAL.value:
            raise ApprovalError(f"{_standing(item)}, so there is nothing to approve")
        if Autonomy(item.autonomy) == Autonomy.DRAFT_ONLY:
            return self._hand_over(session, item, actor, content_hash)
        self._require_read(item, content_hash)
        now = self.clock.now()
        timeless = ActionKind(item.kind) in TIMELESS_KINDS  # goes out as soon as it is approved
        if item.scheduled_for < now - ON_TIME and not timeless:
            raise ApprovalError("its planned time has passed; pick a new time first")
        decision = self.policy.evaluate(
            session,
            kind=ActionKind(item.kind),
            channel=item.channel,
            audience=item.audience,
            when=now if timeless else max(item.scheduled_for, now),
            exclude_id=item.id,
            include_pending=False,
            enforce_volume=(item.brief or {}).get("source") != "moment",
        )
        if not decision.allowed:
            raise ApprovalError(
                "it cannot go out then: " + "; ".join(decision.reasons) + ". Pick another time."
            )
        ok = transition(
            session,
            item.id,
            {ItemStatus.PENDING_APPROVAL},
            ItemStatus.SCHEDULED,
            approved_by=actor,
            approved_at=now,
            approved_hash=content_hash,
            scheduled_for=decision.when,
            veto_deadline=None,
        )
        if not ok:
            raise ApprovalError(_CHANGED)
        audit.record(
            session, actor, "item.approved", item.id, content_hash=content_hash, scheduled_for=decision.when
        )
        return ItemStatus.SCHEDULED

    def take(self, session: Session, item_id: str, actor: str, content_hash: str) -> ItemStatus:
        """Give a post that lacks only its picture to the person who decides. They post it themselves, with a
        picture of their own."""
        self._require_decider(actor)
        item = get_item(session, item_id)
        report = report_of(item)
        if item.status != ItemStatus.NEEDS_ATTENTION.value or not (report and report.lacks_a_picture):
            raise ApprovalError(f"{_standing(item)}, so you cannot take it over")
        return self._hand_over(session, item, actor, content_hash)

    def _hand_over(self, session: Session, item: ItemRow, actor: str, content_hash: str) -> ItemStatus:
        """From now on it counts as sent: the person who takes it sends it, or gives it back."""
        self._require_read(item, content_hash)
        now = self.clock.now()
        ok = transition(
            session,
            item.id,
            {ItemStatus(item.status)},
            ItemStatus.HANDED_OFF,
            approved_by=actor,
            approved_at=now,
            approved_hash=content_hash,
            published_at=now,
        )
        if not ok:
            raise ApprovalError(_CHANGED)
        audit.record(session, actor, "item.handed_off", item.id, content_hash=content_hash)
        return ItemStatus.HANDED_OFF

    @staticmethod
    def _require_read(item: ItemRow, content_hash: str) -> None:
        if not content_hash or content_hash != item.content_hash:
            raise ApprovalError("the text changed after you read it; read it again before you say OK")

    def reject(self, session: Session, item_id: str, actor: str, reason: str = "") -> None:
        self._require_decider(actor)
        allowed = {
            ItemStatus.PENDING_APPROVAL,
            ItemStatus.CHECK_FAILED,
            ItemStatus.NEEDS_ATTENTION,
            ItemStatus.PLANNED,
            ItemStatus.SCHEDULED,
            ItemStatus.FAILED,
        }
        if not transition(session, item_id, allowed, ItemStatus.REJECTED, error=reason or None):
            raise ApprovalError(f"{_standing(get_item(session, item_id))}, so it cannot be rejected any more")
        audit.record(session, actor, "item.rejected", item_id, reason=reason)

    def withdraw(self, session: Session, item_id: str, actor: str, reason: str = "") -> None:
        """Take an OK back while the message has not gone out yet; it waits for an OK again. This is also how
        a person stops a message that the rules would send on their own (auto_with_veto), and gives back one
        that they took to send it themselves and did not send."""
        self._require_decider(actor)
        item = get_item(session, item_id)
        observed = ItemStatus(item.status)
        if observed not in (ItemStatus.SCHEDULED, ItemStatus.HANDED_OFF):
            raise ApprovalError(f"{_standing(item)}, so there is no OK to take back")
        action = (
            "item.handed_back"
            if observed == ItemStatus.HANDED_OFF
            else "item.vetoed"
            if item.approved_by in SYSTEM_APPROVERS
            else "item.approval_withdrawn"
        )
        if not transition(session, item_id, {observed}, _undecided(item), **_NO_APPROVAL):
            raise ApprovalError("too late: it is going out right now")
        audit.record(session, actor, action, item_id, reason=reason)

    def take_back_missed(self, session: Session, item_id: str) -> None:
        """For the publisher, which holds the item: its day passed before it could go out, so the OK it had
        for that day no longer counts. It waits for a new time and a new OK."""
        transition(
            session,
            item_id,
            {ItemStatus.PUBLISHING},
            ItemStatus.PENDING_APPROVAL,
            publish_attempts=ItemRow.publish_attempts - 1,  # it was never tried
            **_NO_APPROVAL,
        )
        audit.record(session, "agent:publisher", "item.missed", item_id)

    def ask_for_change(self, session: Session, item_id: str, actor: str, wish: str) -> None:
        """Send a draft back to the writer with what a person wants to be different. Any OK it had is gone;
        the new version is checked and waits for an OK like every other."""
        self._require_decider(actor)
        wish = wish.strip()
        if not wish:
            raise ApprovalError("say what should be different, so that the writer can change it")
        item = get_item(session, item_id)
        redraftable = {
            ItemStatus.PENDING_APPROVAL.value,
            ItemStatus.NEEDS_ATTENTION.value,
            ItemStatus.SCHEDULED.value,
        }
        if item.status not in redraftable or item.content is None:
            raise ApprovalError(f"{_standing(item)}, so the writer cannot change it now")
        brief = dict(item.brief or {})
        brief["asked"] = [*brief.get("asked", []), wish]
        ok = transition(
            session,
            item_id,
            {ItemStatus(item.status)},
            ItemStatus.CHECK_FAILED,
            brief=brief,
            error=None,
            **_NO_APPROVAL,
        )
        if not ok:
            raise ApprovalError(_CHANGED)
        audit.record(session, actor, "item.change_asked", item_id, reason=wish)

    def restore(self, session: Session, item_id: str, actor: str) -> ItemStatus:
        """Bring back an item a person rejected, or one that was let go because nobody decided in time.
        Nothing is approved by this: it waits for an OK as before, for a person's help if its checks had
        failed, or for the writer if it had no text yet."""
        self._require_decider(actor)
        item = get_item(session, item_id)
        observed = ItemStatus(item.status)
        let_go = observed == ItemStatus.CANCELLED and ActionKind(item.kind) not in TIMELESS_KINDS
        if observed != ItemStatus.REJECTED and not let_go:
            raise ApprovalError(f"{_standing(item)}, so there is nothing to bring back")
        target = _undecided(item)
        if not transition(session, item_id, {observed}, target, error=None, **_NO_APPROVAL):
            raise ApprovalError(_CHANGED)
        audit.record(session, actor, "item.restored", item_id, status=target.value)
        return target

    def reschedule(self, session: Session, item_id: str, actor: str, when: datetime) -> datetime:
        self._require_decider(actor)
        item = get_item(session, item_id)
        movable = {
            ItemStatus.PENDING_APPROVAL.value,
            ItemStatus.SCHEDULED.value,
            ItemStatus.NEEDS_ATTENTION.value,
            ItemStatus.FAILED.value,
        }
        if item.status not in movable:
            raise ApprovalError(f"{_standing(item)}, so its time cannot change")
        observed = ItemStatus(item.status)
        when = ensure_utc(when)
        if when < self.clock.now():
            raise ApprovalError("the new time is in the past")
        decision = self.policy.evaluate(
            session,
            kind=ActionKind(item.kind),
            channel=item.channel,
            audience=item.audience,
            when=when,
            exclude_id=item.id,
            include_pending=item.status != ItemStatus.SCHEDULED.value,
            enforce_volume=(item.brief or {}).get("source") != "moment",
        )
        if not decision.allowed:
            raise ApprovalError("; ".join(decision.reasons))
        target = observed
        values: dict[str, Any] = {"scheduled_for": decision.when}
        if observed == ItemStatus.FAILED and item.approved_hash == item.content_hash:
            target = ItemStatus.SCHEDULED
            values.update(publish_attempts=0, next_attempt_at=None)
        if not transition(session, item_id, {observed}, target, **values):
            raise ApprovalError(_CHANGED)
        audit.record(session, actor, "item.rescheduled", item_id, scheduled_for=decision.when)
        return decision.when

    def edit(
        self,
        session: Session,
        item_id: str,
        actor: str,
        content: Content,
        check: Callable[[ItemRow, Content], CheckReport],
        *,
        action: str = "item.edited",
    ) -> CheckReport:
        """A person edits the content. The approval is cleared and the checks run again."""
        self._require_decider(actor)
        item = get_item(session, item_id)
        editable = {
            ItemStatus.PENDING_APPROVAL.value,
            ItemStatus.NEEDS_ATTENTION.value,
            ItemStatus.CHECK_FAILED.value,
            ItemStatus.SCHEDULED.value,
        }
        if item.status not in editable:
            raise ApprovalError(f"{_standing(item)}, so its text cannot change")
        observed, before = ItemStatus(item.status), item.content_hash
        report = check(item, content)  # may take a while: the publisher can claim a scheduled item meanwhile
        ok = transition(
            session,
            item_id,
            {observed},
            ItemStatus.NEEDS_ATTENTION if report.blocking else ItemStatus.PENDING_APPROVAL,
            **content_values(content),
            check_report=report.model_dump(mode="json"),
            **_NO_APPROVAL,
        )
        if not ok:
            raise ApprovalError(_CHANGED)
        audit.record(
            session,
            actor,
            action,
            item_id,
            before=before,
            after=item.content_hash,
            errors=len(report.blocking),
            doubts=len(report.doubts),
        )
        return report

    def recheck(
        self,
        session: Session,
        item_id: str,
        actor: str,
        check: Callable[[ItemRow, Content], CheckReport],
    ) -> CheckReport:
        """Check a message again as it stands, after a person confirmed what the checker had doubts about."""
        content = content_of(get_item(session, item_id))
        if content is None:
            raise ApprovalError("it has no text yet that could be checked")
        return self.edit(session, item_id, actor, content, check, action="item.rechecked")
