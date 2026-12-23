"""Signals: the numbers agents look at (sign-ups or orders by day and referral source, daily activity, ...).

Each source returns ``SignalPoint(metric, day, value, dims)``; the importer upserts them into ``signals``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, timedelta
from typing import Any, ClassVar

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from marketing_agent.config import AppConfig, SourceConfig
from marketing_agent.db import SignalRow, utcnow
from marketing_agent.models import SignalPoint


class SignalSource(ABC):
    Settings: ClassVar[type[BaseModel]]

    def __init__(self, name: str, settings: Any, conf: SourceConfig, cfg: AppConfig) -> None:
        self.name = name
        self.settings = settings
        self.conf = conf
        self.cfg = cfg

    @abstractmethod
    def fetch(self, since: date) -> Iterable[SignalPoint]: ...


def build_sources(cfg: AppConfig) -> list[SignalSource]:
    from marketing_agent.registry import adapter_class, parse_settings

    sources: list[SignalSource] = []
    for name, conf in cfg.signals.sources.items():
        if not conf.enabled:
            continue
        cls = adapter_class("signals", conf.type)
        sources.append(
            cls(name, parse_settings(cls, conf.settings, f"signals.sources.{name}.settings"), conf, cfg)
        )
    return sources


def upsert_points(session: Session, source: str, points: Iterable[SignalPoint]) -> int:
    count = 0
    for p in points:
        key = SignalRow.key_for(p.dims)
        row = session.scalars(
            select(SignalRow).where(
                SignalRow.source == source,
                SignalRow.metric == p.metric,
                SignalRow.day == p.day,
                SignalRow.dims_key == key,
            )
        ).first()
        if row is None:
            session.add(
                SignalRow(
                    source=source, metric=p.metric, day=p.day, value=float(p.value), dims=p.dims, dims_key=key
                )
            )
        else:
            row.value = float(p.value)
            row.ingested_at = utcnow()
        count += 1
    session.flush()
    return count


def metric_value(
    session: Session,
    metric: str,
    *,
    end: date,
    window_days: int,
    aggregate: str = "sum",
    filters: dict[str, str] | None = None,
) -> float | None:
    start = end - timedelta(days=window_days - 1)
    rows = list(
        session.scalars(
            select(SignalRow).where(SignalRow.metric == metric, SignalRow.day >= start, SignalRow.day <= end)
        )
    )
    if filters:
        rows = [r for r in rows if all(str(r.dims.get(k)) == v for k, v in filters.items())]
    if not rows:
        return None
    if aggregate == "last":
        latest = max(r.day for r in rows)
        return sum(r.value for r in rows if r.day == latest)
    total = sum(r.value for r in rows)
    if aggregate == "avg":
        days = len({r.day for r in rows})
        return total / days if days else None
    return total


def summarize(
    session: Session, *, end: date, days: int, max_dims: int = 12, exclude_sources: Iterable[str] = ()
) -> dict[str, Any]:
    """Compact overview for prompts: per metric, this window vs the previous one, and the top dimensions."""
    start = end - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)
    query = select(SignalRow).where(SignalRow.day >= prev_start, SignalRow.day <= end)
    if excluded := list(exclude_sources):
        query = query.where(SignalRow.source.not_in(excluded))
    rows = list(session.scalars(query))
    out: dict[str, Any] = {}
    by_metric: dict[str, list[SignalRow]] = defaultdict(list)
    for r in rows:
        by_metric[r.metric].append(r)
    for metric, mrows in sorted(by_metric.items()):
        current = [r for r in mrows if r.day >= start]
        previous = [r for r in mrows if r.day < start]
        breakdown: dict[str, float] = defaultdict(float)
        for r in current:
            label = ", ".join(f"{k}={v}" for k, v in sorted(r.dims.items())) or "total"
            breakdown[label] += r.value
        top = dict(sorted(breakdown.items(), key=lambda kv: -kv[1])[:max_dims])
        out[metric] = {
            "this_period": round(sum(r.value for r in current), 2),
            "previous_period": round(sum(r.value for r in previous), 2),
            "by_dimension": {k: round(v, 2) for k, v in top.items()},
        }
    return out
