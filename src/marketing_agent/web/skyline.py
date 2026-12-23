"""The year's plan as a picture: a skyline in which each phase is as wide as it is long and as tall as it is
busy, with a mark for every day that matters. The dashboard and the interview draw the same one."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from marketing_agent.config import CapRule
from marketing_agent.policy import emails_a_week
from marketing_agent.season import Phase, SeasonPlan
from marketing_agent.web import words


@dataclass
class Block:
    """A phase on the year's axis. ``height`` is how many messages a week it has, in percent of the busiest
    phase."""

    name: str
    dates: str
    goal: str
    why: str
    places: list[str]
    per_week: str
    left: float
    width: float
    height: float
    state: str  # past, now, next


@dataclass
class Flag:
    """A day that matters."""

    left: float
    date: date
    title: str
    brief: str
    why: str
    places: list[str]
    past: bool


@dataclass
class Year:
    blocks: list[Block]
    flags: list[Flag]
    months: list[tuple[float, str]]
    today: float


def _weekly(phase: Phase) -> int:
    return sum(phase.weekly_budget.values())


def skyline(
    season: SeasonPlan,
    today: date,
    place: Callable[[str], str],
    *,
    lists: Collection[str] = (),
    caps: Sequence[CapRule] = (),
) -> Year | None:
    """``place`` names a channel the way people know it. ``lists`` are the email channels, which send no more
    than ``caps`` allow."""
    phases, moments = season.phases, season.moments
    if not phases:
        return None
    start = min(today, min(p.start for p in phases)).replace(day=1)
    end = max(today, max(p.end for p in phases), *(m.date for m in moments)) + timedelta(days=1)
    total = (end - start).days

    def at(value: date) -> float:
        return round(100 * (value - start).days / total, 3)

    busiest = max(_weekly(p) for p in phases) or 1
    blocks = [
        Block(
            name=p.name,
            dates=f"{p.start.day} {p.start:%b} to {p.end.day} {p.end:%b}",
            goal=words.plain(p.goal),
            why=words.plain(p.why),
            places=[place(c) for c in p.channels],
            per_week=words.per_week(p.weekly_budget, emails_a_week(caps, lists, p.channels)),
            left=at(p.start),
            width=round(100 * ((p.end - p.start).days + 1) / total, 3),
            height=round(100 * max(_weekly(p) / busiest, 0.06), 1),
            state="past" if p.end < today else "now" if p.contains(today) else "next",
        )
        for p in sorted(phases, key=lambda p: p.start)
    ]
    flags = [
        Flag(
            left=at(m.date),
            date=m.date,
            title=words.plain(m.title),
            brief=words.plain(m.brief),
            why=words.plain(m.why),
            places=[place(c) for c in m.channels],
            past=m.date < today,
        )
        for m in sorted(moments, key=lambda m: m.date)
    ]
    months = []
    month = start
    while month < end:
        months.append((at(month), f"{month:%b}"))
        month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    return Year(blocks=blocks, flags=flags, months=months, today=at(today))
