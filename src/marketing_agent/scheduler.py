"""Runs the jobs on the cron schedules from ``schedule:`` inside the ``serve`` process.

A run is made up for, however late: a computer that was off or asleep at 02:30 plans when it is back, and what
failed is tried again after an hour.

You can also leave the scheduler off (``serve --no-scheduler``) and call ``marketing-agent run <job>`` from
cron, systemd timers or Kubernetes CronJobs. Locks keep the two approaches from colliding.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import func, select

from marketing_agent.db import Database, JobRunRow
from marketing_agent.pipeline import Pipeline

log = logging.getLogger(__name__)

RETRY_AFTER = timedelta(hours=1)


def build_scheduler(pipeline: Pipeline) -> BackgroundScheduler:
    cfg = pipeline.app.cfg
    scheduler = BackgroundScheduler(
        timezone=cfg.project.timezone,
        # The team does one thing after the other, in the order it is due. Publishing has a worker of its own,
        # so that a long writing session holds up no message.
        executors={"default": ThreadPoolExecutor(1), "publish": ThreadPoolExecutor(1)},
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": None},
    )

    def run(job: str) -> None:
        try:
            pipeline.run_job(job)
        except Exception:
            log.exception("scheduled job %s failed", job)
            again = datetime.now(UTC) + RETRY_AFTER
            entry = scheduler.get_job(job)
            if entry and entry.next_run_time and entry.next_run_time > again:
                scheduler.modify_job(job, next_run_time=again)

    last_runs = _last_runs(pipeline.app.db)
    schedule = cfg.schedule.model_dump()
    for job, expr in schedule.items():
        if not expr:
            continue
        if job == "scout" and not cfg.scout.enabled:
            continue
        if job == "signals" and not cfg.imports_signals():
            continue
        trigger = CronTrigger.from_crontab(expr, timezone=cfg.project.timezone)
        options: dict[str, Any] = {"id": job, "name": job}
        if job == "publish":
            options["executor"] = "publish"
        if last_runs:  # go on from there; a time that has passed meanwhile is due at once
            since = last_runs.get(job) or min(last_runs.values())
            options["next_run_time"] = trigger.get_next_fire_time(None, since)
        scheduler.add_job(run, trigger, args=[job], **options)
        log.info("scheduled %s: %s", job, expr)
    return scheduler


def _last_runs(db: Database) -> dict[str, datetime]:
    """When each job last started. Empty for a team that has not worked yet: it has missed nothing."""
    with db.session() as session:
        rows = session.execute(select(JobRunRow.job, func.max(JobRunRow.started_at)).group_by(JobRunRow.job))
        return {job: started for job, started in rows}
