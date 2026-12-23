"""The Planner decides what should happen in the next days.

Four sources, in this order:
1. moments from the season plan (dated, written by people) become items deterministically;
2. triggers fire when a signal crosses a threshold;
3. each message of an active retention program becomes a template item, once per language and version;
4. the model proposes actions for the remaining weekly budget of the current phase.

Every proposal passes the policy engine (timing, caps, cooldowns) before it becomes an item.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from marketing_agent import audit
from marketing_agent.agents.base import context_block, render_prompt
from marketing_agent.app import App
from marketing_agent.channels.base import channel_network
from marketing_agent.clock import local_to_utc, to_local
from marketing_agent.db import ItemRow
from marketing_agent.languages import language_name
from marketing_agent.llm import complete_json
from marketing_agent.measurement import STATS_SOURCE, metric_name, results
from marketing_agent.models import ACTIVE_STATUSES, COMMITTED_STATUSES, ActionKind, Brief, ItemStatus
from marketing_agent.repository import transition
from marketing_agent.retention import spec_for
from marketing_agent.season import Phase
from marketing_agent.signals import metric_value, summarize

log = logging.getLogger(__name__)

RESULTS_DAYS = 28  # how far back the planner looks at what brought results


class PlannedAction(BaseModel):
    kind: Literal["email_campaign", "social_post", "outreach"]
    channel: str
    audience: str | None = None
    language: str
    scheduled_for: datetime
    intent: str
    angle: str = ""
    reason: str
    cta_link: str | None = None
    recipient: str | None = Field(default=None, description="For outreach: who to contact")


class PlanOutput(BaseModel):
    actions: list[PlannedAction] = Field(default_factory=list)
    notes: str = ""


@dataclass
class PlanResult:
    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)


class Planner:
    def __init__(self, app: App) -> None:
        self.app = app
        self.cfg = app.cfg

    # ------------------------------------------------------------------ entry point

    def run(self) -> PlanResult:
        result = PlanResult()
        now = self.app.clock.now()
        today = to_local(now, self.app.tz).date()
        horizon_end = today + timedelta(days=self.cfg.project.horizon_days)
        self._moments(result, now, today, horizon_end)
        self._triggers(result, now, today)
        self._retention(result, now)
        phase = self.app.season.phase_at(today)
        if phase is not None and len(result.created) < self.cfg.policy.max_new_items_per_run:
            self._model(result, now, today, horizon_end, phase)
        return result

    # ------------------------------------------------------------------ helpers

    def _languages(self, channel: str, audience: str | None, explicit: list[str]) -> list[str]:
        if explicit:
            return explicit
        conf = self.cfg.channels[channel]
        if audience and audience in conf.audiences and conf.audiences[audience].language:
            return [str(conf.audiences[audience].language)]
        if conf.language:
            return [conf.language]
        return [str(self.cfg.project.default_language)]

    def _kind_for(self, channel: str) -> ActionKind:
        return (
            ActionKind.EMAIL_CAMPAIGN
            if self.cfg.channels[channel].kind == "email"
            else ActionKind.SOCIAL_POST
        )

    def _create(
        self,
        result: PlanResult,
        *,
        kind: ActionKind,
        channel: str,
        audience: str | None,
        language: str,
        when: datetime,
        brief: Brief,
        dedupe_key: str | None,
        enforce_volume: bool = True,
    ) -> None:
        label = f"{kind.value} on {channel} ({language}) at {when:%Y-%m-%d %H:%M} UTC"
        if len(result.created) >= self.cfg.policy.max_new_items_per_run:
            result.skipped.append(f"{label}: max_new_items_per_run reached")
            return
        with self.app.db.session() as session:
            if (
                dedupe_key
                and session.scalars(select(ItemRow.id).where(ItemRow.dedupe_key == dedupe_key)).first()
            ):
                return
            decision = self.app.policy.evaluate(
                session,
                kind=kind,
                channel=channel if kind != ActionKind.OUTREACH else "outreach",
                audience=audience,
                when=when,
                enforce_volume=enforce_volume,
            )
            if not decision.allowed:
                result.skipped.append(f"{label}: " + "; ".join(decision.reasons))
                audit.record(
                    session, "agent:planner", "plan.skipped", None, label=label, reasons=decision.reasons
                )
                return
            item = ItemRow(
                kind=kind.value,
                channel=channel if kind != ActionKind.OUTREACH else "outreach",
                audience=audience,
                language=language,
                status=ItemStatus.PLANNED.value,
                autonomy=self.app.policy.autonomy_for(kind, channel).value,
                brief=brief.model_dump(mode="json"),
                scheduled_for=decision.when,
                dedupe_key=dedupe_key,
                campaign=self.app.season.campaign,
                created_by=f"agent:planner:{brief.source}",
            )
            session.add(item)
            session.flush()
            audit.record(
                session,
                "agent:planner",
                "item.planned",
                item.id,
                source=brief.source,
                ref=brief.ref,
                channel=item.channel,
                scheduled_for=decision.when,
            )
            result.created.append(item.id)

    # ------------------------------------------------------------------ 1. moments

    def _moments(self, result: PlanResult, now: datetime, today: date, horizon_end: date) -> None:
        enabled = self.cfg.outbound_channels()
        for moment in self.app.season.moments_between(today, horizon_end):
            when = local_to_utc(datetime.combine(moment.date, moment.time), self.app.tz)
            if when < now:
                continue
            for channel in moment.channels:
                if channel not in enabled:
                    continue
                kind = self._kind_for(channel)
                audience = moment.audience if kind == ActionKind.EMAIL_CAMPAIGN else None
                if kind == ActionKind.EMAIL_CAMPAIGN and not audience:
                    result.skipped.append(f"moment {moment.id}: email channel {channel} needs an audience")
                    continue
                for language in self._languages(channel, audience, moment.languages):
                    self._create(
                        result,
                        kind=kind,
                        channel=channel,
                        audience=audience,
                        language=language,
                        when=when,
                        brief=Brief(
                            intent=moment.brief,
                            angle=moment.title,
                            reason=moment.why or "season plan moment",
                            cta_link=moment.cta_link,
                            source="moment",
                            ref=moment.id,
                        ),
                        dedupe_key=f"moment:{moment.id}:{channel}:{audience or '-'}:{language}",
                        enforce_volume=False,
                    )

    # ------------------------------------------------------------------ 2. triggers

    def _triggers(self, result: PlanResult, now: datetime, today: date) -> None:
        phase = self.app.season.phase_at(today)
        for trigger in self.app.season.triggers:
            if trigger.phases and (phase is None or phase.name not in trigger.phases):
                continue
            with self.app.db.session() as session:
                observed = metric_value(
                    session,
                    trigger.metric,
                    end=today,
                    window_days=trigger.condition.window_days,
                    aggregate=trigger.condition.aggregate,
                    filters=trigger.filter,
                )
                if observed is None or not trigger.condition.holds(observed):
                    continue
                since = now - timedelta(days=trigger.cooldown_days)
                recent = [
                    row
                    for row in session.scalars(
                        select(ItemRow).where(
                            ItemRow.created_at >= since, ItemRow.dedupe_key.like(f"trigger:{trigger.id}:%")
                        )
                    )
                ]
                if recent:
                    continue
            action = trigger.action
            if action.channel not in self.cfg.outbound_channels():
                continue
            kind = self._kind_for(action.channel)
            send = local_to_utc(datetime.combine(today, action.send_time), self.app.tz)
            if send < now:
                send = local_to_utc(
                    datetime.combine(today + timedelta(days=1), action.send_time), self.app.tz
                )
            for language in self._languages(action.channel, action.audience, action.languages):
                self._create(
                    result,
                    kind=kind,
                    channel=action.channel,
                    audience=action.audience,
                    language=language,
                    when=send,
                    brief=Brief(
                        intent=action.intent,
                        reason=f"trigger {trigger.id}: {trigger.metric} = {observed:g} "
                        f"({trigger.condition.op} {trigger.condition.value:g})",
                        cta_link=action.cta_link,
                        source="trigger",
                        ref=trigger.id,
                    ),
                    dedupe_key=f"trigger:{trigger.id}:{today.isoformat()}:{action.channel}:{language}",
                )

    # ------------------------------------------------------------------ 3. retention programs

    def _retention(self, result: PlanResult, now: datetime) -> None:
        """One template per message of each active program and language. A program changed in retention.yaml
        gets new drafts: the drafts of its earlier version that are not handed off yet are cancelled, and so
        are those of programs, messages or languages that were removed or switched off."""
        plan = self.app.retention
        wanted: dict[str, tuple[str, Brief, str]] = {}
        for program in plan.active():
            for message in program.messages:
                spec = spec_for(plan, program, message, email_subject_max=self.cfg.checks.email_subject_max)
                brief = Brief(
                    intent=message.says,
                    angle=program.name,
                    reason=f"retention program {program.id}: {program.hypothesis or program.need}".strip(),
                    # A push notification carries no link: tapping it opens the product.
                    cta_link=None if program.channel == "push" else program.cta_link,
                    source="retention",
                    ref=spec.key,
                    template=spec.model_dump(mode="json"),
                )
                for language in program.languages or [str(self.cfg.project.default_language)]:
                    key = f"retention:{program.id}:{message.id}:{language}:{spec.version}"
                    wanted[key] = (program.audience, brief, language)
        self._cancel_outdated(result, set(wanted))
        for key, (audience, brief, language) in wanted.items():
            self._create(
                result,
                kind=ActionKind.RETENTION_MESSAGE,
                channel=str(plan.hand_off),
                audience=audience,
                language=language,
                when=now,
                brief=brief,
                dedupe_key=key,
                enforce_volume=False,
            )

    def _cancel_outdated(self, result: PlanResult, wanted: set[str]) -> None:
        open_statuses = ACTIVE_STATUSES | {ItemStatus.NEEDS_ATTENTION}
        with self.app.db.session() as session:
            outdated = [
                (row.id, ItemStatus(row.status))
                for row in session.scalars(
                    select(ItemRow).where(
                        ItemRow.kind == ActionKind.RETENTION_MESSAGE.value,
                        ItemRow.status.in_([s.value for s in open_statuses]),
                    )
                )
                if row.dedupe_key not in wanted
            ]
            for item_id, observed in outdated:
                if observed == ItemStatus.PUBLISHING:
                    continue  # going to the product right now; the next version replaces it there
                # The key is released, so the same version can come back if the program is switched on again.
                if transition(
                    session,
                    item_id,
                    {observed},
                    ItemStatus.CANCELLED,
                    dedupe_key=None,
                    error="retention.yaml no longer asks for this version: the program, the message or its "
                    "languages changed, or the program was switched off",
                ):
                    audit.record(
                        session, "agent:planner", "item.cancelled", item_id, reason="retention.yaml changed"
                    )
                    result.cancelled.append(item_id)

    # ------------------------------------------------------------------ 4. model

    def _budget(self, phase: Phase, today: date) -> dict[str, int]:
        week_start = today - timedelta(days=today.weekday())
        start = local_to_utc(datetime.combine(week_start, datetime.min.time()), self.app.tz)
        end = start + timedelta(days=7)
        statuses = [s.value for s in ACTIVE_STATUSES | COMMITTED_STATUSES]
        with self.app.db.session() as session:
            kinds = session.scalars(
                select(ItemRow.kind).where(
                    ItemRow.status.in_(statuses), ItemRow.scheduled_for >= start, ItemRow.scheduled_for < end
                )
            ).all()
        return {
            kind: max(0, limit - sum(1 for k in kinds if k == kind))
            for kind, limit in phase.weekly_budget.items()
        }

    def _model(self, result: PlanResult, now: datetime, today: date, horizon_end: date, phase: Phase) -> None:
        budget = self._budget(phase, today)
        if not any(budget.values()):
            return
        enabled = self.cfg.outbound_channels()
        channels = [
            {
                "name": name,
                "kind": conf.kind,
                "network": channel_network(self.cfg, name) or conf.type,
                "language": conf.language,
                "description": conf.description,
                "audiences": list(conf.audiences),
                "audience_descriptions": {k: a.description for k, a in conf.audiences.items()},
            }
            for name, conf in enabled.items()
            if not phase.channels or name in phase.channels
        ]
        with self.app.db.session() as session:
            recent = list(
                session.scalars(
                    select(ItemRow)
                    .where(ItemRow.scheduled_for >= now - timedelta(days=21))
                    .order_by(ItemRow.scheduled_for.desc())
                    .limit(40)
                )
            )
            recent_items = [
                {
                    "kind": r.kind,
                    "channel": r.channel,
                    "audience": r.audience,
                    "status": r.status,
                    "when": f"{to_local(r.scheduled_for, self.app.tz):%Y-%m-%d %H:%M}",
                    "intent": (r.brief or {}).get("intent", ""),
                    **(
                        {"rejected_because": r.error}
                        if r.error and r.status == ItemStatus.REJECTED.value
                        else {}
                    ),
                }
                for r in recent
            ]
            signals = summarize(session, end=today, days=7, exclude_sources=[STATS_SOURCE])
            measured = results(
                session,
                self.cfg,
                self.app.tz,
                self.app.season.campaign,
                start=today - timedelta(days=RESULTS_DAYS),
                end=today - timedelta(days=1),
            )
        kb = self.app.kb
        days = [f"{today + timedelta(days=n):%Y-%m-%d %A}" for n in range((horizon_end - today).days + 1)]
        context = {
            "today": days[0],
            "horizon": days,
            "timezone": self.cfg.project.timezone,
            "languages": self.cfg.project.languages,
            "product": kb.facts.product.name,
            "phase": phase.model_dump(mode="json"),
            "budget_remaining": budget,
            "channels": channels,
            "links": kb.facts.links,
            "recent_items": recent_items,
            "signals_last_7_days": signals,
            f"results_last_{RESULTS_DAYS}_days": measured.for_prompt(),
        }
        system = render_prompt(
            "planner",
            product=kb.facts.product.name,
            result=metric_name(self.cfg.signals.conversion_metric),
            org=kb.facts.organization.name,
            team_language=language_name(str(self.cfg.project.default_language)),
            timezone=self.cfg.project.timezone,
            knowledge=kb.prompt_context(internal=True),
        )
        plan = complete_json(
            self.app.llm.for_role("planner"), system=system, user=context_block(context), schema=PlanOutput
        )
        remaining = dict(budget)
        for action in plan.actions:
            label = f"{action.kind} on {action.channel}"
            problem = self._validate(action, enabled, phase, today, horizon_end, remaining)
            if problem:
                result.skipped.append(f"{label}: {problem}")
                continue
            remaining[action.kind] = remaining.get(action.kind, 0) - 1
            when = (
                local_to_utc(action.scheduled_for.replace(tzinfo=None), self.app.tz)
                if action.scheduled_for.tzinfo is None
                else action.scheduled_for
            )
            self._create(
                result,
                kind=ActionKind(action.kind),
                channel=action.channel,
                audience=action.audience,
                language=action.language,
                when=max(when, now + timedelta(minutes=30)),
                brief=Brief(
                    intent=action.intent,
                    angle=action.angle,
                    reason=action.reason,
                    cta_link=action.cta_link,
                    source="planner",
                    notes=action.recipient or "",
                ),
                dedupe_key=None,
            )

    def _validate(
        self,
        action: PlannedAction,
        enabled: Mapping[str, object],
        phase: Phase,
        today: date,
        horizon_end: date,
        remaining: dict[str, int],
    ) -> str | None:
        if remaining.get(action.kind, 0) <= 0:
            return "no budget left for this kind this week"
        if action.language not in self.cfg.project.languages:
            return f"language {action.language} is not configured"
        local_day = (
            action.scheduled_for.date()
            if action.scheduled_for.tzinfo is None
            else to_local(action.scheduled_for, self.app.tz).date()
        )
        if not today <= local_day <= horizon_end:
            return "outside the planning horizon"
        if action.cta_link and self.app.kb.link(action.cta_link) is None:
            return f"unknown cta_link {action.cta_link!r}"
        if action.kind == "outreach":
            return None
        if action.channel not in enabled:
            return "unknown or disabled channel"
        if phase.channels and action.channel not in phase.channels:
            return "channel not active in this phase"
        conf = self.cfg.channels[action.channel]
        expected = "email" if action.kind == "email_campaign" else "social"
        if conf.kind != expected:
            return f"{action.channel} is a {conf.kind} channel"
        if action.kind == "email_campaign" and (not action.audience or action.audience not in conf.audiences):
            return "email campaigns need one of the channel's audiences"
        return None
