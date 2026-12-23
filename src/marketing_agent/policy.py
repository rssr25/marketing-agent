"""Hard rules, enforced in code rather than in prompts.

* autonomy: how far each action may go without a person, never above the ceilings in ``MAX_AUTONOMY``
* timing: quiet hours, blocked weekdays and blackout dates move an action to the next allowed slot
* volume: caps per channel (rolling windows) and a cooldown per email audience
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from fnmatch import fnmatch
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from marketing_agent.clock import ensure_utc
from marketing_agent.config import WEEKDAYS, AppConfig, CapRule
from marketing_agent.models import (
    COMMITTED_STATUSES,
    MAX_AUTONOMY,
    OPEN_STATUSES,
    ActionKind,
    Autonomy,
    ItemStatus,
)
from marketing_agent.repository import count_items

OUTBOUND_KINDS = {ActionKind.EMAIL_CAMPAIGN, ActionKind.SOCIAL_POST}
ON_TIME = timedelta(hours=1)  # up to this late, a message still goes out as planned


def emails_a_week(
    caps: Iterable[CapRule], lists: Iterable[str], planned: Collection[str] = ()
) -> float | None:
    """How many emails a week the caps leave room for on the email channels ``lists``: on those a phase plans
    with, or on all when it names no channel. None when nothing limits them."""
    lists, caps = list(lists), list(caps)
    if not lists:
        return None
    room = 0.0
    for name in lists:
        if planned and name not in planned:
            continue
        limits = [
            7 * cap.max_items / cap.per_days
            for cap in caps
            if cap.kind in (None, ActionKind.EMAIL_CAMPAIGN.value) and fnmatch(name, cap.channel)
        ]
        if not limits:
            return None
        room += min(limits)
    return room


@dataclass
class PolicyDecision:
    allowed: bool
    when: datetime
    reasons: list[str] = field(default_factory=list)
    adjusted: bool = False


class PolicyEngine:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.policy = cfg.policy
        self.tz = ZoneInfo(cfg.project.timezone)

    def in_words(self) -> list[str]:
        """The timing and volume rules for whoever plans, who then proposes nothing that they turn down."""
        rules = [
            f"at most {cap.max_items} {cap.kind or 'message'} per {cap.per_days} day(s) on {cap.channel}"
            for cap in self.policy.caps
        ]
        if days := self.policy.audience_cooldown_days:
            rules.append(f"at least {days} days between two emails to the same audience")
        if quiet := self.policy.quiet_hours:
            rules.append(f"nothing between {quiet.start:%H:%M} and {quiet.end:%H:%M}")
        for kind, weekdays in self.policy.blocked_weekdays.items():
            rules.append(f"no {'message' if kind == '*' else kind} on {', '.join(weekdays)}")
        if self.policy.blackout_dates:
            rules.append(f"nothing on {', '.join(str(day) for day in self.policy.blackout_dates)}")
        return rules

    # ------------------------------------------------------------------ autonomy

    def autonomy_for(self, kind: ActionKind, channel: str) -> Autonomy:
        configured = self.policy.channel_autonomy.get(channel) or self.policy.autonomy.get(kind.value)
        level = Autonomy(configured) if configured else Autonomy.ONE_TAP
        return Autonomy.most_restrictive(level, MAX_AUTONOMY[kind])

    # ------------------------------------------------------------------ timing

    def _blocked_day(self, kind: ActionKind, local: datetime) -> bool:
        if local.date() in self.policy.blackout_dates:
            return True
        blocked = self.policy.blocked_weekdays.get(kind.value, []) + self.policy.blocked_weekdays.get("*", [])
        return WEEKDAYS[local.weekday()] in blocked

    def _quiet_until(self, local: datetime) -> datetime | None:
        """If ``local`` falls in quiet hours, return when they end; otherwise None."""
        quiet = self.policy.quiet_hours
        if quiet is None or quiet.start == quiet.end:
            return None
        t = local.timetz().replace(tzinfo=None)
        if quiet.start < quiet.end:
            if quiet.start <= t < quiet.end:
                return local.replace(hour=quiet.end.hour, minute=quiet.end.minute, second=0, microsecond=0)
            return None
        if t >= quiet.start:
            nxt = local + timedelta(days=1)
            return nxt.replace(hour=quiet.end.hour, minute=quiet.end.minute, second=0, microsecond=0)
        if t < quiet.end:
            return local.replace(hour=quiet.end.hour, minute=quiet.end.minute, second=0, microsecond=0)
        return None

    def _day_start(self) -> time:
        return self.policy.quiet_hours.end if self.policy.quiet_hours else time(9, 0)

    def next_allowed_time(self, kind: ActionKind, when: datetime) -> datetime:
        """Earliest moment at or after ``when`` that respects quiet hours, weekdays and blackout dates."""
        if kind not in OUTBOUND_KINDS:
            return ensure_utc(when)
        local = ensure_utc(when).astimezone(self.tz)
        for _ in range(120):
            if self._blocked_day(kind, local):
                start = self._day_start()
                local = (local + timedelta(days=1)).replace(
                    hour=start.hour, minute=start.minute, second=0, microsecond=0
                )
                continue
            quiet_end = self._quiet_until(local)
            if quiet_end is not None:
                local = quiet_end
                continue
            return local.astimezone(ensure_utc(when).tzinfo)
        raise ValueError("no allowed time found within 120 days; check blackout dates and blocked weekdays")

    def time_to_send(self, kind: ActionKind, planned: datetime, now: datetime) -> datetime | None:
        """When a message planned for ``planned`` goes out at the earliest, seen from ``now``. None if that
        would be on another day, because nothing was running or sending was paused: its words, and the OK
        they got, were for that day."""
        planned, now = ensure_utc(planned), ensure_utc(now)
        when = self.next_allowed_time(kind, planned if now - planned <= ON_TIME else now)
        another_day = when.astimezone(self.tz).date() != planned.astimezone(self.tz).date()
        return None if when > planned and another_day else when

    # ------------------------------------------------------------------ volume

    def evaluate(
        self,
        session: Session,
        *,
        kind: ActionKind,
        channel: str,
        audience: str | None,
        when: datetime,
        exclude_id: str | None = None,
        include_pending: bool = True,
        enforce_volume: bool = True,
        fixed_ahead: Collection[tuple[datetime, str | None]] = (),
    ) -> PolicyDecision:
        """Check timing and volume rules. ``enforce_volume=False`` (used for moments that people put in the
        season plan) still applies timing rules but skips caps and cooldowns. ``fixed_ahead``: when, and to
        whom, messages go out on this channel that are certain but too far ahead to be stored yet."""
        when = ensure_utc(when)
        adjusted_when = self.next_allowed_time(kind, when)
        decision = PolicyDecision(allowed=True, when=adjusted_when, adjusted=adjusted_when != when)
        if decision.adjusted:
            local = adjusted_when.astimezone(self.tz)
            decision.reasons.append(
                f"moved to {local:%a %d %b %H:%M} (quiet hours, weekday or blackout rule)"
            )
        if kind not in OUTBOUND_KINDS or not enforce_volume:
            return decision

        statuses: set[ItemStatus] = set(COMMITTED_STATUSES)
        if include_pending:
            statuses |= OPEN_STATUSES

        for rule in self.policy.caps:
            if rule.kind and rule.kind != kind.value:
                continue
            if not fnmatch(channel, rule.channel):
                continue
            window = timedelta(days=rule.per_days)
            before = count_items(
                session,
                channel_pattern=rule.channel,
                kind=rule.kind,
                start=adjusted_when - window + timedelta(seconds=1),
                end=adjusted_when + timedelta(seconds=1),
                statuses=statuses,
                exclude_id=exclude_id,
            )
            after = count_items(
                session,
                channel_pattern=rule.channel,
                kind=rule.kind,
                start=adjusted_when,
                end=adjusted_when + window,
                statuses=statuses,
                exclude_id=exclude_id,
            ) + sum(1 for at, _ in fixed_ahead if adjusted_when <= at < adjusted_when + window)
            if before >= rule.max_items or after >= rule.max_items:
                decision.allowed = False
                decision.reasons.append(
                    f"cap reached: at most {rule.max_items} item(s) per {rule.per_days} day(s) "
                    f"on '{rule.channel}'" + (f" for {rule.kind}" if rule.kind else "")
                )

        cooldown = self.policy.audience_cooldown_days
        if kind == ActionKind.EMAIL_CAMPAIGN and audience and cooldown > 0:
            window = timedelta(days=cooldown)
            nearby = count_items(
                session,
                channel=channel,
                audience=audience,
                kind=kind.value,
                start=adjusted_when - window,
                end=adjusted_when + window,
                statuses=statuses,
                exclude_id=exclude_id,
            )
            soon = (at - adjusted_when < window for at, whom in fixed_ahead if whom == audience)
            if nearby or any(soon):
                decision.allowed = False
                decision.reasons.append(
                    f"audience '{audience}' on '{channel}' already has an email within {cooldown} day(s)"
                )
        return decision
