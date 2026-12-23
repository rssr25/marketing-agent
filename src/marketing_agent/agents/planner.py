"""The Planner decides what should happen in the next days.

Four sources, in this order:
1. moments from the season plan (dated, written by people) become items deterministically;
2. triggers fire when a signal crosses a threshold;
3. each message of an active retention program becomes a template item, once per language and version;
4. the model proposes actions for what is left of the weekly budgets, week by week.

Every proposal passes the policy engine (timing, caps, cooldowns) before it becomes an item.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from itertools import groupby
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select

from marketing_agent import audit
from marketing_agent.agents.base import context_block, render_prompt
from marketing_agent.app import App
from marketing_agent.channels.base import channel_needs_media, channel_network
from marketing_agent.clock import local_to_utc, to_local
from marketing_agent.db import ItemRow
from marketing_agent.languages import language_name
from marketing_agent.llm import complete_json
from marketing_agent.measurement import STATS_SOURCE, metric_name, results
from marketing_agent.models import (
    COMMITTED_STATUSES,
    OPEN_STATUSES,
    TIMELESS_KINDS,
    ActionKind,
    Brief,
    ItemStatus,
)
from marketing_agent.pictures import REST_DAYS, free_from, library_for
from marketing_agent.repository import report_of, transition
from marketing_agent.retention import spec_for
from marketing_agent.season import Phase
from marketing_agent.signals import metric_value, summarize

log = logging.getLogger(__name__)

RESULTS_DAYS = 28  # how far back the planner looks at what brought results
LET_GO_AFTER = timedelta(days=3)  # how long past its time a message still waits for someone to decide
CALLED_OFF = {ItemStatus.REJECTED.value, ItemStatus.CANCELLED.value}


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
class Week:
    """The days ahead in one calendar week that belong to one phase, and what they may still take."""

    phase: Phase
    days: list[date]
    left: dict[str, int]

    def takes(self, channel: str) -> bool:
        return not self.phase.channels or channel in self.phase.channels


@dataclass
class PlanResult:
    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    let_go: list[str] = field(default_factory=list)


def _what_it_lacked(item: ItemRow) -> str:
    """Why a message was still not ready when its day passed."""
    report = report_of(item)
    if item.content is None:
        return "it was not written in time"
    if report and report.lacks_a_picture:
        return "nobody gave it a picture in time"
    if report and report.blocking:
        return "nobody put it right in time"
    return "nobody said OK in time"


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
        self._let_go(result, now)
        self._moments(result, now, today, horizon_end)
        self._triggers(result, now, today)
        self._retention(result, now)
        if len(result.created) < self.cfg.policy.max_new_items_per_run:
            self._model(result, now, today, self._weeks(today, horizon_end))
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
    ) -> bool:
        """Put it into the plan, if the rules allow it. Returns whether it is in there now."""
        label = f"{kind.value} on {channel} ({language}) at {when:%Y-%m-%d %H:%M} UTC"
        if len(result.created) >= self.cfg.policy.max_new_items_per_run:
            result.skipped.append(f"{label}: max_new_items_per_run reached")
            return False
        with self.app.db.session() as session:
            if (
                dedupe_key
                and session.scalars(select(ItemRow.id).where(ItemRow.dedupe_key == dedupe_key)).first()
            ):
                return False
            decision = self.app.policy.evaluate(
                session,
                kind=kind,
                channel=channel if kind != ActionKind.OUTREACH else "outreach",
                audience=audience,
                when=when,
                enforce_volume=enforce_volume,
                fixed_ahead=self._fixed_ahead(channel),
            )
            if not decision.allowed:
                result.skipped.append(f"{label}: " + "; ".join(decision.reasons))
                audit.record(
                    session, "agent:planner", "plan.skipped", None, label=label, reasons=decision.reasons
                )
                return False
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
            return True

    def _let_go(self, result: PlanResult, now: datetime) -> None:
        """Call off what nobody decided on, days after it should have gone out. It would only bury what can
        still go out. What failed on its way out stays, for someone to look into."""
        undecided = OPEN_STATUSES - {ItemStatus.SCHEDULED, ItemStatus.PUBLISHING}
        with self.app.db.session() as session:
            overdue = session.scalars(
                select(ItemRow).where(
                    ItemRow.kind.not_in([kind.value for kind in TIMELESS_KINDS]),
                    ItemRow.status.in_([s.value for s in undecided]),
                    ItemRow.scheduled_for < now - LET_GO_AFTER,
                    ItemRow.publish_attempts == 0,
                )
            ).all()
            for item in overdue:
                why = _what_it_lacked(item)
                if transition(session, item.id, {ItemStatus(item.status)}, ItemStatus.CANCELLED, error=why):
                    audit.record(session, "agent:planner", "item.let_go", item.id, reason=why)
                    result.let_go.append(item.id)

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
        with self.app.db.session() as session:
            outdated = [
                (row.id, ItemStatus(row.status))
                for row in session.scalars(
                    select(ItemRow).where(
                        ItemRow.kind == ActionKind.RETENTION_MESSAGE.value,
                        ItemRow.status.in_([s.value for s in OPEN_STATUSES]),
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

    def _weeks(self, today: date, horizon_end: date) -> list[Week]:
        """The days to plan by calendar week and phase, each with what is left of its phase's weekly budget.
        They start tomorrow, because someone has to read a message before it goes out. A week ahead comes up
        once all of it is in sight, so that it is planned as a whole."""
        this_monday = today - timedelta(days=today.weekday())
        start = local_to_utc(datetime.combine(this_monday, datetime.min.time()), self.app.tz)
        # What was let go keeps its place: a team that cannot keep up does not get more to read.
        statuses = [s.value for s in OPEN_STATUSES | COMMITTED_STATUSES | {ItemStatus.CANCELLED}]
        with self.app.db.session() as session:
            taken = [
                (kind, to_local(when, self.app.tz).date())
                for kind, when in session.execute(
                    select(ItemRow.kind, ItemRow.scheduled_for).where(
                        ItemRow.status.in_(statuses), ItemRow.scheduled_for >= start
                    )
                )
            ]

        def part_of(day: date) -> tuple[date, Phase | None]:
            return day - timedelta(days=day.weekday()), self.app.season.phase_at(day)

        def room(kind: str, limit: int, since: date, until: date) -> int:
            share = math.ceil(limit * ((until - since).days + 1) / 7)
            return max(0, share - sum(1 for k, day in taken if k == kind and since <= day <= until))

        weeks: list[Week] = []
        ahead = [today + timedelta(days=n + 1) for n in range((horizon_end - today).days)]
        for (monday, phase), run in groupby(ahead, key=part_of):
            if phase is None:
                continue
            days = list(run)
            since, until = max(monday, phase.start), min(monday + timedelta(days=6), phase.end)
            if until > horizon_end and since > today:
                continue
            # Started late, a week does not get everything crammed into its last days.
            left = {
                kind: min(room(kind, limit, since, until), room(kind, limit, days[0], days[-1]))
                for kind, limit in phase.weekly_budget.items()
            }
            weeks.append(Week(phase, days, left))
        return weeks

    def _fixed_ahead(self, channel: str) -> list[tuple[datetime, str | None]]:
        """When, and to whom, the moments go out there that are beyond the horizon, so not among the items."""
        seen = to_local(self.app.clock.now(), self.app.tz).date() + timedelta(
            days=self.cfg.project.horizon_days
        )
        return [
            (local_to_utc(datetime.combine(moment.date, moment.time), self.app.tz), moment.audience)
            for moment in self.app.season.moments
            if moment.date > seen and channel in moment.channels
        ]

    def _mail_days(self, weeks: list[Week]) -> dict[str, list[date]]:
        """For each email channel, the days on which the rules leave room for an email to one of its lists."""
        found: dict[str, list[date]] = {}
        with self.app.db.session() as session:
            for name, conf in self.cfg.outbound_channels().items():
                if conf.kind != "email":
                    continue
                found[name], fixed_ahead = [], self._fixed_ahead(name)
                for day in (day for week in weeks if week.takes(name) for day in week.days):
                    noon = local_to_utc(datetime.combine(day, time(12)), self.app.tz)
                    for audience in conf.audiences:
                        decision = self.app.policy.evaluate(
                            session,
                            kind=ActionKind.EMAIL_CAMPAIGN,
                            channel=name,
                            audience=audience,
                            when=noon,
                            fixed_ahead=fixed_ahead,
                        )
                        if decision.allowed and to_local(decision.when, self.app.tz).date() == day:
                            found[name].append(day)
                            break
        return found

    def _model(self, result: PlanResult, now: datetime, today: date, weeks: list[Week]) -> None:
        mail_days = self._mail_days(weeks)
        for ahead in weeks:
            if not any(day in ahead.days for days in mail_days.values() for day in days):
                ahead.left.pop(ActionKind.EMAIL_CAMPAIGN.value, None)
        weeks = [week for week in weeks if any(week.left.values())]
        if not weeks:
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
                **self._pictures(name),
                **({"days": [str(day) for day in mail_days[name]]} if name in mail_days else {}),
            }
            for name, conf in enabled.items()
            if any(week.takes(name) for week in weeks) and mail_days.get(name) != []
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
                    **({f"{r.status}_because": r.error} if r.error and r.status in CALLED_OFF else {}),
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
        context = {
            "today": f"{today:%Y-%m-%d %A}",
            "weeks": [
                {
                    "days": [f"{day:%Y-%m-%d %A}" for day in week.days],
                    "phase": week.phase.model_dump(mode="json", exclude={"weekly_budget"}),
                    "budget_left": week.left,
                }
                for week in weeks
            ],
            "rules": self.app.policy.in_words(),
            "timezone": self.cfg.project.timezone,
            "languages": self.cfg.project.languages,
            "product": kb.facts.product.name,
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
            at_most=self.cfg.policy.max_new_items_per_run - len(result.created),
            rest_days=REST_DAYS,
            knowledge=kb.prompt_context(internal=True),
        )
        plan = complete_json(
            self.app.llm.for_role("planner"), system=system, user=context_block(context), schema=PlanOutput
        )
        for action in plan.actions:
            when = local_to_utc(action.scheduled_for, self.app.tz)
            day = to_local(when, self.app.tz).date()
            week = next((week for week in weeks if day in week.days), None)
            problem = self._validate(action, enabled, week)
            if problem or week is None:
                result.skipped.append(f"{action.kind} on {action.channel}: {problem}")
                continue
            brief = Brief(
                intent=action.intent,
                angle=action.angle,
                reason=action.reason,
                cta_link=action.cta_link,
                source="planner",
                notes=action.recipient or "",
            )
            if self._create(
                result,
                kind=ActionKind(action.kind),
                channel=action.channel,
                audience=action.audience,
                language=action.language,
                when=max(when, now + timedelta(minutes=30)),
                brief=brief,
                dedupe_key=None,
            ):
                week.left[action.kind] -= 1

    def _pictures(self, channel: str) -> dict[str, object]:
        """What the library holds for a channel that takes no post without a picture, and from when on."""
        if not channel_needs_media(self.cfg, channel):
            return {}
        language = self._languages(channel, None, [])[0]
        library = library_for(self.app, ActionKind.SOCIAL_POST.value, channel)
        free = free_from(self.app, channel, language)
        pictures = [
            {"shows": a.alt_for(language) or a.id} | ({"free_from": free[a.id]} if a.id in free else {})
            for a in library
        ]
        return {"needs_a_picture": True, "pictures": pictures}

    def _validate(
        self,
        action: PlannedAction,
        enabled: Mapping[str, object],
        week: Week | None,
    ) -> str | None:
        if week is None:
            return f"{action.scheduled_for:%Y-%m-%d} is not one of the days to plan"
        if week.left.get(action.kind, 0) <= 0:
            return "no budget left for this kind that week"
        if action.language not in self.cfg.project.languages:
            return f"language {action.language} is not configured"
        if action.cta_link and self.app.kb.link(action.cta_link) is None:
            return f"unknown cta_link {action.cta_link!r}"
        if action.kind == "outreach":
            return None
        if action.channel not in enabled:
            return "unknown or disabled channel"
        if not week.takes(action.channel):
            return "channel not active in this phase"
        conf = self.cfg.channels[action.channel]
        expected = "email" if action.kind == "email_campaign" else "social"
        if conf.kind != expected:
            return f"{action.channel} is a {conf.kind} channel"
        if action.kind == "email_campaign" and (not action.audience or action.audience not in conf.audiences):
            return "email campaigns need one of the channel's audiences"
        return None
