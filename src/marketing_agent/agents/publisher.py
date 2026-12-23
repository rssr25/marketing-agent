"""The Publisher is the only component that uses provider credentials.

Before sending it re-verifies everything: the kill switch, that the approved content hash still matches the
content, timing and volume rules. Sending is at-most-once: an item is moved to ``publishing`` atomically
first, and an item interrupted mid-send is flagged for a person instead of being retried blindly.

Retention message templates are not sent to people: they are handed to the product through a product
channel, and the product sends them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from marketing_agent import audit
from marketing_agent.app import App
from marketing_agent.channels.base import EmailChannel
from marketing_agent.db import ItemRow, utcnow
from marketing_agent.errors import AdapterError, ConfigError, MarketingAgentError
from marketing_agent.measurement import STATS_SOURCE, email_points
from marketing_agent.models import ActionKind, Content, ItemStatus, PublishResult
from marketing_agent.policy import ON_TIME
from marketing_agent.rendering import RenderedEmail, render_email, render_social
from marketing_agent.repository import content_of, due_items, get_item, is_paused, transition
from marketing_agent.retention import DIRECT_CHANNELS, UNSUBSCRIBE_VARIABLE, hand_off_payload, spec_of
from marketing_agent.signals import upsert_points

log = logging.getLogger(__name__)

STUCK_AFTER = timedelta(minutes=30)


@dataclass
class PublishRun:
    paused: bool = False
    published: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    retrying: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)  # their day passed first; they need a new time
    flagged: list[str] = field(default_factory=list)


@dataclass
class StatsRun:
    updated: list[str] = field(default_factory=list)
    not_reported: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


class Publisher:
    def __init__(self, app: App) -> None:
        self.app = app

    def run(self) -> PublishRun:
        run = PublishRun()
        self._flag_stuck(run)
        with self.app.db.session() as session:
            if is_paused(session, self.app.cfg.project.paused):
                run.paused = True
                return run
            ids = [i.id for i in due_items(session, self.app.clock.now())]
        for item_id in ids:
            self.publish_one(item_id, run)
        return run

    # ------------------------------------------------------------------ steps

    def _flag_stuck(self, run: PublishRun) -> None:
        cutoff = self.app.clock.now() - STUCK_AFTER
        with self.app.db.session() as session:
            stuck = list(
                session.scalars(
                    select(ItemRow).where(
                        ItemRow.status == ItemStatus.PUBLISHING.value, ItemRow.updated_at < cutoff
                    )
                )
            )
            for item in stuck:
                if not transition(  # the send may have finished since the query
                    session,
                    item.id,
                    {ItemStatus.PUBLISHING},
                    ItemStatus.NEEDS_ATTENTION,
                    error="publishing was interrupted; check the provider before trying again",
                ):
                    continue
                audit.record(session, "agent:publisher", "item.stuck", item.id)
                run.flagged.append(item.id)
        for item_id in run.flagged:
            with self.app.db.session() as session:
                self.app.notify_item("needs_attention", get_item(session, item_id))

    def publish_one(self, item_id: str, run: PublishRun | None = None) -> None:
        run = run or PublishRun()
        now = self.app.clock.now()
        with self.app.db.session() as session:
            claimed = session.execute(
                update(ItemRow)
                .where(ItemRow.id == item_id, ItemRow.status == ItemStatus.SCHEDULED.value)
                .values(
                    status=ItemStatus.PUBLISHING.value,
                    publish_attempts=ItemRow.publish_attempts + 1,
                    updated_at=utcnow(),
                )
            )
            if getattr(claimed, "rowcount", 0) != 1:
                return
            item = get_item(session, item_id)
            session.refresh(item)
            problem = self._preflight(session, item)
            if problem == "deferred":
                run.deferred.append(item_id)
                return
            if problem == "missed":
                run.missed.append(item_id)
            elif problem:
                transition(
                    session, item_id, {ItemStatus.PUBLISHING}, ItemStatus.NEEDS_ATTENTION, error=problem
                )
                audit.record(session, "agent:publisher", "publish.blocked", item_id, reason=problem)
                run.flagged.append(item_id)
            content = content_of(item)
            snapshot = (item.kind, item.channel, item.audience, item.language, item.publish_attempts)
            sent_hash = item.content_hash
            brief, approved_at = dict(item.brief or {}), item.approved_at
        if problem or content is None:
            with self.app.db.session() as session:
                event = "pending_approval" if problem == "missed" else "needs_attention"
                self.app.notify_item(event, get_item(session, item_id))
            return

        kind, channel, audience, language, attempts = snapshot
        try:
            if kind == ActionKind.RETENTION_MESSAGE.value:
                result = self._hand_off(
                    channel, language, item_id, content, sent_hash or "", brief, approved_at
                )
            else:
                result = self._send(ActionKind(kind), channel, audience, language, item_id, content)
        except AdapterError as exc:
            self._on_failure(item_id, str(exc), transient=exc.transient, attempts=attempts, run=run)
            return
        except ConfigError as exc:
            self._on_failure(item_id, str(exc), transient=False, attempts=attempts, run=run)
            return
        except Exception as exc:  # unexpected: never retry blindly
            log.exception("unexpected error publishing %s", item_id)
            self._on_failure(item_id, f"unexpected error: {exc}", transient=False, attempts=attempts, run=run)
            return

        with self.app.db.session() as session:
            done = transition(
                session,
                item_id,
                {ItemStatus.PUBLISHING},
                ItemStatus.PUBLISHED,
                external_id=result.external_id,
                external_url=result.url,
                published_at=now,
                error=None,
                next_attempt_at=None,
            )
            item = get_item(session, item_id)
            if not done:
                # It went out, but someone moved the item during the send (another instance flagged it as
                # stuck, for example). Record what happened instead of a normal publication.
                log.error("item %s was sent but is now %s; see its audit log", item_id, item.status)
                audit.record(
                    session,
                    "agent:publisher",
                    "publish.conflict",
                    item_id,
                    status=item.status,
                    external_id=result.external_id,
                    url=result.url,
                    content_hash=sent_hash,
                    details=result.details,
                )
                run.flagged.append(item_id)
                self.app.notify_item("needs_attention", item)
                return
            basis = None
            conf = self.app.cfg.channels.get(channel)
            if conf and audience and audience in conf.audiences:
                basis = conf.audiences[audience].basis
            audit.record(
                session,
                "agent:publisher",
                "item.published",
                item_id,
                channel=channel,
                audience=audience,
                legal_basis=basis,
                external_id=result.external_id,
                content_hash=sent_hash,
                approved_by=item.approved_by,
                details=result.details,
            )
            run.published.append(item_id)
            self.app.notify_item("published", item)

    def _preflight(self, session: Session, item: ItemRow) -> str | None:
        """Why it cannot go out now, or None. What is "deferred" goes out later the same day; what "missed"
        its day is back with whoever decides."""
        if item.kind in (ActionKind.OUTREACH.value, ActionKind.REPORT.value):
            return f"{item.kind} items are never published automatically"
        if not item.content or not item.content_hash:
            return "item has no content"
        if not item.approved_by or item.approved_hash != item.content_hash:
            return "the content changed after it was approved; it needs a new approval"
        if item.kind == ActionKind.RETENTION_MESSAGE.value:
            spec = spec_of(item.brief)
            if spec is None:
                return "this retention message has lost its program"
            if spec.minors and spec.channel in DIRECT_CHANNELS:
                return f"{spec.channel} to an audience with children under 16 is never handed to the product"
            current = self.app.retention.current_spec(
                spec.program, spec.message, email_subject_max=self.app.cfg.checks.email_subject_max
            )
            if current is None:
                return "retention.yaml no longer runs this program or message, or switched the program off"
            if current.version != spec.version:
                return (
                    "retention.yaml changed this program after the template was drafted; the plan job "
                    "drafts it again"
                )
            return None  # not sent to people at a set time: timing and volume rules are the product's
        now, planned = self.app.clock.now(), item.scheduled_for
        when = self.app.policy.time_to_send(ActionKind(item.kind), planned, now)
        if when is None:
            self.app.approvals.take_back_missed(session, item.id)
            return "missed"
        if when > now:
            transition(  # a deferral is not a failed attempt
                session,
                item.id,
                {ItemStatus.PUBLISHING},
                ItemStatus.SCHEDULED,
                scheduled_for=when,
                publish_attempts=ItemRow.publish_attempts - 1,
            )
            audit.record(session, "agent:publisher", "publish.deferred", item.id, until=when)
            return "deferred"
        decision = self.app.policy.evaluate(
            session,
            kind=ActionKind(item.kind),
            channel=item.channel,
            audience=item.audience,
            when=planned if now - planned <= ON_TIME else now,
            exclude_id=item.id,
            include_pending=False,
            enforce_volume=(item.brief or {}).get("source") != "moment",
        )
        if not decision.allowed:
            return "; ".join(decision.reasons)
        return None

    def _on_failure(
        self, item_id: str, message: str, *, transient: bool, attempts: int, run: PublishRun
    ) -> None:
        max_attempts = self.app.cfg.policy.max_publish_attempts
        with self.app.db.session() as session:
            if transient and attempts < max_attempts:
                retry_at = self.app.clock.now() + timedelta(minutes=5 * 2 ** (attempts - 1))
                transition(
                    session,
                    item_id,
                    {ItemStatus.PUBLISHING},
                    ItemStatus.SCHEDULED,
                    error=message,
                    next_attempt_at=retry_at,
                )
                audit.record(
                    session, "agent:publisher", "publish.retry", item_id, error=message, retry_at=retry_at
                )
                run.retrying.append(item_id)
                return
            transition(session, item_id, {ItemStatus.PUBLISHING}, ItemStatus.FAILED, error=message)
            audit.record(session, "agent:publisher", "publish.failed", item_id, error=message)
            run.failed.append(item_id)
            self.app.notify_item("failed", get_item(session, item_id))

    # ------------------------------------------------------------------ sending

    def render_email_for(
        self,
        channel: EmailChannel,
        audience: str | None,
        language: str,
        content: Content,
        *,
        preview: bool = False,
    ) -> RenderedEmail:
        conf = self.app.cfg.channels[channel.name]
        note = conf.audiences[audience].description if audience and audience in conf.audiences else ""
        placeholder = channel.unsubscribe_placeholder(language)
        rendered = render_email(
            content,
            self.app.kb,
            language=language,
            unsubscribe=placeholder,
            audience_note=note,
            brand=self.app.cfg.brand,
        )
        if preview and not getattr(channel, "test_keeps_placeholders", False):
            rendered = rendered.with_unsubscribe(
                placeholder, f"{self.app.cfg.project.public_base_url}/unsubscribe/preview"
            )
        return rendered

    def _send(
        self,
        kind: ActionKind,
        channel_name: str,
        audience: str | None,
        language: str,
        item_id: str,
        content: Content,
    ) -> PublishResult:
        if kind == ActionKind.EMAIL_CAMPAIGN:
            channel = self.app.email_channel(channel_name)
            conf = self.app.cfg.channels[channel_name]
            if not audience or audience not in conf.audiences:
                raise ConfigError(f"audience {audience!r} is not configured on {channel_name}")
            rendered = self.render_email_for(channel, audience, language, content)
            return channel.send_campaign(
                rendered, audience_key=audience, audience=conf.audiences[audience], item_id=item_id
            )
        if kind == ActionKind.SOCIAL_POST:
            social = self.app.social_channel(channel_name)
            return social.publish(render_social(content, language), item_id=item_id)
        raise ConfigError(f"cannot publish {kind.value}")

    def _hand_off(
        self,
        channel_name: str,
        language: str,
        item_id: str,
        content: Content,
        content_hash: str,
        brief: dict[str, object],
        approved_at: datetime | None,
    ) -> PublishResult:
        spec = spec_of(brief)
        if spec is None:
            raise ConfigError("this retention message has lost its program")
        html = text = None
        if spec.channel == "email":
            rendered = render_email(
                content,
                self.app.kb,
                language=language,
                unsubscribe=f"{{{{ {UNSUBSCRIBE_VARIABLE} }}}}",
                brand=self.app.cfg.brand,
            )
            html, text = rendered.html, rendered.text
        payload = hand_off_payload(
            item_id=item_id,
            language=language,
            content_hash=content_hash,
            spec=spec,
            content=content,
            approved_at=approved_at,
            html=html,
            text=text,
        )
        return self.app.product_channel(channel_name).hand_off(payload, item_id=item_id)

    def collect_stats(self) -> StatsRun:
        """Import the statistics of the email campaigns sent in the last ``signals.stats_days`` days as
        signals (source ``email_stats``). A failure is recorded per campaign; the others still go in."""
        run = StatsRun()
        cutoff = self.app.clock.now() - timedelta(days=self.app.cfg.signals.stats_days)
        with self.app.db.session() as session:
            items = list(
                session.scalars(
                    select(ItemRow)
                    .where(
                        ItemRow.kind == ActionKind.EMAIL_CAMPAIGN.value,
                        ItemRow.status == ItemStatus.PUBLISHED.value,
                        ItemRow.external_id.is_not(None),
                        ItemRow.published_at >= cutoff,
                    )
                    .order_by(ItemRow.published_at, ItemRow.id)
                )
            )
        for item in items:
            try:
                channel = self.app.email_channel(item.channel)
                stats = channel.campaign_stats(
                    str(item.external_id), item_id=item.id, sent_at=item.published_at or item.scheduled_for
                )
            except MarketingAgentError as exc:
                log.warning("statistics for item %s failed: %s", item.id, exc)
                run.failed.append(f"email statistics of item {item.id[:8]} on {item.channel}: {exc}")
                continue
            if stats is None:
                run.not_reported.append(item.id)
                continue
            if not stats.metrics():
                run.failed.append(f"email statistics of item {item.id[:8]} on {item.channel}: no numbers")
                continue
            points = email_points(self.app.cfg, self.app.tz, item, stats, self.app.season.campaign)
            with self.app.db.session() as session:
                upsert_points(session, STATS_SOURCE, points)
            run.updated.append(item.id)
        if run.updated:
            with self.app.db.session() as session:
                audit.record(
                    session,
                    "agent:publisher",
                    "signals.imported",
                    None,
                    source=STATS_SOURCE,
                    items=len(run.updated),
                )
        return run

    def send_test(self, item_id: str, recipients: list[str], actor: str) -> None:
        """Send a test copy of an email item (rendered exactly as it will go out) to ``recipients``."""
        with self.app.db.session() as session:
            item = get_item(session, item_id)
            if item.kind != ActionKind.EMAIL_CAMPAIGN.value:
                raise ConfigError("test sends are only available for email campaigns")
            content = content_of(item)
            if content is None:
                raise ConfigError("item has no content yet")
            channel_name, audience, language = item.channel, item.audience, item.language
        channel = self.app.email_channel(channel_name)
        channel.send_test(
            self.render_email_for(channel, audience, language, content, preview=True), recipients
        )
        with self.app.db.session() as session:
            audit.record(session, actor, "item.test_sent", item_id, recipients=recipients)
