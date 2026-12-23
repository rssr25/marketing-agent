"""Jobs and the preparation loop (write -> check -> rewrite -> submit for approval).

Every job runs under a lease lock (safe with several instances) and leaves a record in ``job_runs``.
"""

from __future__ import annotations

import logging
import os
import socket
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from marketing_agent import audit
from marketing_agent.agents.analyst import Analyst
from marketing_agent.agents.checker import Checker
from marketing_agent.agents.planner import Planner
from marketing_agent.agents.publisher import Publisher
from marketing_agent.agents.scout import Scout
from marketing_agent.agents.writer import Writer
from marketing_agent.app import App
from marketing_agent.clock import to_local
from marketing_agent.db import Database, ItemRow, JobRunRow, LockRow, utcnow
from marketing_agent.errors import AdapterError, ConfigError, LLMError
from marketing_agent.measurement import STATS_SOURCE
from marketing_agent.models import (
    TIMELESS_KINDS,
    WAITING_FOR_DRAFT,
    ActionKind,
    CheckReport,
    Content,
    ItemStatus,
)
from marketing_agent.repository import content_of, content_values, get_item, report_of, transition
from marketing_agent.signals import build_sources, upsert_points

log = logging.getLogger(__name__)

JOBS = ("signals", "plan", "prepare", "publish", "analyst", "scout")


def _faults(report: CheckReport) -> tuple[int, int]:
    """How far a draft is from an OK: what blocks it counts before what the model objects to."""
    return len(report.blocking), len(report.doubts)


# --------------------------------------------------------------------------- locks


def acquire_lock(db: Database, name: str, owner: str, ttl: timedelta) -> bool:
    now = utcnow()
    with db.session() as session:
        result = session.execute(
            update(LockRow)
            .where(LockRow.name == name, or_(LockRow.expires_at < now, LockRow.owner == owner))
            .values(owner=owner, expires_at=now + ttl)
        )
        if getattr(result, "rowcount", 0) == 1:
            return True
        if session.get(LockRow, name) is not None:
            return False
        try:
            session.add(LockRow(name=name, owner=owner, expires_at=now + ttl))
            session.flush()
        except IntegrityError:
            return False
    return True


def release_lock(db: Database, name: str, owner: str) -> None:
    with db.session() as session:
        row = session.get(LockRow, name)
        if row is not None and row.owner == owner:
            session.delete(row)


# --------------------------------------------------------------------------- prepare


@dataclass
class PrepareRun:
    submitted: list[str] = field(default_factory=list)
    needs_attention: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class Pipeline:
    def __init__(self, app: App) -> None:
        self.app = app
        self.owner = f"{socket.gethostname()}:{os.getpid()}"
        self.writer = Writer(app)
        self.checker = Checker(app)
        self.planner = Planner(app)
        self.publisher = Publisher(app)

    def check(self, item: ItemRow, content: Content) -> CheckReport:
        return self.checker.check(item, content)

    def prepare(self, limit: int = 20) -> PrepareRun:
        """Write what waits for the writer. A first draft is not worth writing once its day has come and gone
        (nothing was running, say); what a person asked to be changed always is."""
        run = PrepareRun()
        worth_it = or_(
            ItemRow.status != ItemStatus.PLANNED.value,
            ItemRow.scheduled_for > self.app.clock.now(),
            ItemRow.kind.in_([kind.value for kind in TIMELESS_KINDS]),
        )
        with self.app.db.session() as session:
            ids = list(
                session.scalars(
                    select(ItemRow.id)
                    .where(ItemRow.status.in_([s.value for s in WAITING_FOR_DRAFT]), worth_it)
                    .order_by(ItemRow.scheduled_for)
                    .limit(limit)
                )
            )
        for item_id in ids:
            try:
                self.prepare_one(item_id, run)
            except (LLMError, ConfigError) as exc:  # this item cannot be written; the others still can
                log.warning("writing %s failed: %s", item_id, exc)
                run.errors.append(f"{item_id}: {exc}")
                self.record_error(item_id, str(exc))
        return run

    def record_error(self, item_id: str, message: str) -> None:
        with self.app.db.session() as session:
            item = get_item(session, item_id)
            observed = ItemStatus(item.status)
            if observed in WAITING_FOR_DRAFT:  # else a person moved it meanwhile; keep their decision
                timeless = ActionKind(item.kind) in TIMELESS_KINDS
                overdue = item.scheduled_for < self.app.clock.now() and not timeless
                target = ItemStatus.NEEDS_ATTENTION if overdue else observed
                transition(session, item_id, {observed}, target, error=message)
            audit.record(session, "agent:writer", "write.failed", item_id, error=message)

    def prepare_one(self, item_id: str, run: PrepareRun | None = None) -> ItemStatus | None:
        run = run or PrepareRun()
        with self.app.db.session() as session:
            item = get_item(session, item_id)
            if ItemStatus(item.status) not in WAITING_FOR_DRAFT:
                return None
            session.expunge(item)
        max_rewrites = self.app.cfg.checks.max_rewrites
        rewrites = 0
        previous: Content | None = None
        issues = None
        if (item.brief or {}).get("asked"):  # a person wants this draft changed, not a new one
            previous, report = content_of(item), report_of(item)
            issues = report.errors + report.warnings if report else None
        best: tuple[Content, CheckReport] | None = None
        while True:
            content = self.writer.draft(item, previous=previous, issues=issues)
            report = self.checker.check(item, content)
            if best is None or _faults(report) <= _faults(best[1]):
                best = content, report
            if rewrites >= max_rewrites or not any(i.fixable for i in report.errors):
                break  # nothing found, out of rewrites, or only a person can put right what is left
            previous, issues = content, report.errors + report.warnings
            rewrites += 1
        content, report = best  # a rewrite can be worse than what it replaces

        with self.app.db.session() as session:
            row = get_item(session, item_id)
            observed = ItemStatus(row.status)
            # Store the draft only if nobody moved the item meanwhile (a person may have rejected it). The
            # update also locks the row, so the status change below cannot lose a race either.
            stored = observed in WAITING_FOR_DRAFT and transition(
                session,
                item_id,
                {observed},
                observed,
                **content_values(content),
                check_report=report.model_dump(mode="json"),
                rewrite_count=rewrites,
                error=None,
            )
            if not stored:
                log.info("item %s changed while it was being drafted; draft dropped", item_id)
                return None
            audit.record(
                session,
                "agent:writer",
                "item.drafted",
                item_id,
                content_hash=row.content_hash,
                rewrites=rewrites,
                errors=len(report.blocking),
                doubts=len(report.doubts),
                warnings=len(report.warnings),
            )
            if not report.blocking:
                status = self.app.approvals.submit(session, row)
                session.refresh(row)
                run.submitted.append(item_id)
            else:
                blocking = [i.message for i in report.blocking if not i.fixable]
                transition(
                    session,
                    item_id,
                    {observed},
                    ItemStatus.NEEDS_ATTENTION,
                    error=(
                        f"a person has to fix this first: {'; '.join(blocking)}"
                        if blocking
                        else f"checks still failing after {rewrites} rewrite(s)"
                    ),
                )
                status = ItemStatus.NEEDS_ATTENTION
                run.needs_attention.append(item_id)
                audit.record(
                    session,
                    "agent:checker",
                    "item.check_failed",
                    item_id,
                    reasons=[i.message for i in report.blocking],
                )
        with self.app.db.session() as session:
            row = get_item(session, item_id)
            if status == ItemStatus.NEEDS_ATTENTION:
                self.app.notify_item("needs_attention", row)
            else:
                self.app.notify_after_submit(row)
        return status

    # ------------------------------------------------------------------ signals

    def pull_signals(self) -> dict[str, int]:
        """Import every signal source, then the statistics of recent email campaigns. A failing source does
        not stop the others; the job fails at the end, naming each one that failed."""
        today = to_local(self.app.clock.now(), self.app.tz).date()
        since = today - timedelta(days=self.app.cfg.signals.lookback_days)
        counts: dict[str, int] = {}
        errors: list[str] = []
        for source in build_sources(self.app.cfg):
            try:
                points = list(source.fetch(since))
            except Exception as exc:  # reported with the others when the job ends
                log.exception("signal source %s failed", source.name)
                errors.append(f"{source.name}: {exc}")
                continue
            with self.app.db.session() as session:
                counts[source.name] = upsert_points(session, source.name, points)
                audit.record(
                    session, "agent:signals", "signals.imported", None, source=source.name, points=len(points)
                )
        stats = self.publisher.collect_stats()
        if stats.updated or stats.failed:
            counts[STATS_SOURCE] = len(stats.updated)
        errors += stats.failed
        if errors:
            raise AdapterError("some signals could not be imported: " + "; ".join(errors))
        return counts

    # ------------------------------------------------------------------ jobs

    def _job(self, name: str) -> Callable[[], Any]:
        return {
            "signals": self.pull_signals,
            "plan": self.planner.run,
            "prepare": self.prepare,
            "publish": self.publisher.run,
            "analyst": lambda: Analyst(self.app).run(),
            "scout": lambda: Scout(self.app).run(),
        }[name]

    def run_job(self, name: str, *, ttl: timedelta = timedelta(minutes=30)) -> dict[str, Any] | None:
        if name not in JOBS:
            raise ValueError(f"unknown job {name!r}; choose from {', '.join(JOBS)}")
        if not acquire_lock(self.app.db, f"job:{name}", self.owner, ttl):
            log.info("job %s is already running elsewhere; skipping", name)
            return None
        with self.app.db.session() as session:
            record = JobRunRow(job=name, started_at=utcnow())
            session.add(record)
            session.flush()
            run_id = record.id
        status, summary, error = "error", {}, None
        try:
            self.app.refresh()
            summary = _summarize(self._job(name)())
            status = "ok"
            return summary
        except Exception as exc:
            log.exception("job %s failed", name)
            error = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            raise
        finally:
            with self.app.db.session() as session:
                row = session.get(JobRunRow, run_id)
                if row is not None:
                    row.finished_at = utcnow()
                    row.status = status
                    row.summary = summary
                    row.error = error
            release_lock(self.app.db, f"job:{name}", self.owner)

    def cycle(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for job in ("signals", "plan", "prepare", "publish"):
            if job == "signals" and not self.app.cfg.imports_signals():
                continue
            out[job] = self.run_job(job)
        return out


def _summarize(result: Any) -> dict[str, Any]:
    if result is None:
        return {}
    if is_dataclass(result) and not isinstance(result, type):
        data = asdict(result)
        return {k: (len(v) if isinstance(v, list) else v) for k, v in data.items()}
    if isinstance(result, dict):
        return result
    if hasattr(result, "id"):
        return {"id": result.id}
    return {"result": str(result)}
