"""The season plan: phases with goals and budgets, fixed dated moments, and data-driven triggers.

Moments and triggers are deterministic: the system creates their items without asking a model. The planner
model only fills the remaining weekly budget of the current phase.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from marketing_agent.errors import ConfigError


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Phase(_Strict):
    name: str
    start: dt.date
    end: dt.date
    goal: str = ""
    why: str = Field(default="", description="Why this phase and its channels serve the goal")
    channels: list[str] = Field(default_factory=list)
    weekly_budget: dict[str, int] = Field(default_factory=dict)
    notes: str = ""

    @model_validator(mode="after")
    def _order(self) -> Phase:
        if self.end < self.start:
            raise ValueError(f"phase {self.name!r} ends before it starts")
        return self

    def contains(self, day: dt.date) -> bool:
        return self.start <= day <= self.end


class Moment(_Strict):
    id: str
    date: dt.date
    time: dt.time = dt.time(9, 0)
    title: str
    brief: str
    why: str = Field(default="", description="Why this moment matters; becomes the reason on its items")
    channels: list[str]
    audience: str | None = None
    languages: list[str] = Field(default_factory=list)
    cta_link: str | None = None


class TriggerCondition(_Strict):
    op: Literal["<", "<=", ">", ">=", "==", "!="]
    value: float
    window_days: int = Field(default=1, ge=1)
    aggregate: Literal["sum", "avg", "last"] = "sum"

    def holds(self, observed: float) -> bool:
        return {
            "<": observed < self.value,
            "<=": observed <= self.value,
            ">": observed > self.value,
            ">=": observed >= self.value,
            "==": observed == self.value,
            "!=": observed != self.value,
        }[self.op]


class TriggerAction(_Strict):
    channel: str
    audience: str | None = None
    intent: str
    languages: list[str] = Field(default_factory=list)
    cta_link: str | None = None
    send_time: dt.time = dt.time(9, 0)


class Trigger(_Strict):
    id: str
    metric: str
    filter: dict[str, str] = Field(default_factory=dict)
    condition: TriggerCondition
    action: TriggerAction
    cooldown_days: int = Field(default=7, ge=0)
    phases: list[str] = Field(default_factory=list)


class SeasonPlan(_Strict):
    campaign: str
    phases: list[Phase] = Field(default_factory=list)
    moments: list[Moment] = Field(default_factory=list)
    triggers: list[Trigger] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> SeasonPlan:
        for label, ids in (
            ("moment", [m.id for m in self.moments]),
            ("trigger", [t.id for t in self.triggers]),
        ):
            if len(ids) != len(set(ids)):
                raise ValueError(f"duplicate {label} ids")
        return self

    def phase_at(self, day: dt.date) -> Phase | None:
        return next((p for p in self.phases if p.contains(day)), None)

    def moments_between(self, start: dt.date, end: dt.date) -> list[Moment]:
        return [m for m in self.moments if start <= m.date <= end]


def empty_season(campaign: str = "always-on") -> SeasonPlan:
    return SeasonPlan(campaign=campaign)


def load_season(path: Path | None, *, channels: set[str] | None = None) -> SeasonPlan:
    if path is None:
        return empty_season()
    if not path.exists():
        raise ConfigError(f"season plan not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        plan = SeasonPlan.model_validate(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(f"cannot parse {path}: {exc}") from exc
    except ValidationError as exc:
        raise ConfigError(f"invalid season plan {path}:\n{exc}") from exc
    if channels is not None:
        unknown: set[str] = set()
        for phase in plan.phases:
            unknown.update(set(phase.channels) - channels)
        for moment in plan.moments:
            unknown.update(set(moment.channels) - channels)
        for trigger in plan.triggers:
            if trigger.action.channel not in channels:
                unknown.add(trigger.action.channel)
        if unknown:
            raise ConfigError(
                f"season plan refers to unknown or disabled channels (email or social): {sorted(unknown)}"
            )
    return plan
