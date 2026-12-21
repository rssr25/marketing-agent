"""Runs the jobs on the cron schedules from ``schedule:`` inside the ``serve`` process.

You can also leave the scheduler off (``serve --no-scheduler``) and call ``marketing-agent run <job>`` from
cron, systemd timers or Kubernetes CronJobs. Locks keep the two approaches from colliding.
"""

from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from marketing_agent.pipeline import Pipeline

log = logging.getLogger(__name__)


def _safe(pipeline: Pipeline, job: str) -> None:
    try:
        pipeline.run_job(job)
    except Exception:
        log.exception("scheduled job %s failed", job)


def build_scheduler(pipeline: Pipeline) -> BackgroundScheduler:
    cfg = pipeline.app.cfg
    scheduler = BackgroundScheduler(
        timezone=cfg.project.timezone, job_defaults={"coalesce": True, "max_instances": 1}
    )
    schedule = cfg.schedule.model_dump()
    for job, expr in schedule.items():
        if not expr:
            continue
        if job == "scout" and not cfg.scout.enabled:
            continue
        if job == "signals" and not cfg.imports_signals():
            continue
        trigger = CronTrigger.from_crontab(expr, timezone=cfg.project.timezone)
        scheduler.add_job(_safe, trigger, args=[pipeline, job], id=job, name=job, misfire_grace_time=300)
        log.info("scheduled %s: %s", job, expr)
    return scheduler
