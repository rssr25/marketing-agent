"""A project in operation: its dashboard in the browser and its jobs on their schedule.

``serve`` runs it for a project that exists. ``onboard`` shows the interview first; once that has written the
project, the dashboard takes its place at the same address and the team starts to work.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

from marketing_agent.app import App
from marketing_agent.config import load_config
from marketing_agent.onboarding.web import create_onboarding_app
from marketing_agent.pipeline import Pipeline
from marketing_agent.scheduler import build_scheduler
from marketing_agent.web.app import create_app
from marketing_agent.web.auth import LOCAL_USER


class Dashboard:
    """The dashboard, and with ``scheduler`` the jobs on their schedule in the same process."""

    def __init__(self, app: App, *, scheduler: bool = True) -> None:
        self.app = app
        app.db.upgrade()
        pipeline = Pipeline(app)
        self.web = create_app(app, pipeline, on_timer=scheduler)
        self._scheduler = build_scheduler(pipeline) if scheduler else None

    def start(self) -> None:
        if self._scheduler:
            self._scheduler.start()

    def close(self) -> None:
        if self._scheduler and self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        self.app.close()


class FrontDoor:
    """One address for a project from its first day: the interview, then the dashboard."""

    def __init__(self, folder: Path, *, base_url: str, scheduler: bool = True, **interview: Any) -> None:
        self.folder = folder
        self.scheduler = scheduler
        self.dashboard: Dashboard | None = None
        self._lock = threading.Lock()
        self._inside: ASGIApp = create_onboarding_app(
            folder, base_url=base_url, open_dashboard=self.open_dashboard, **interview
        )

    def open_dashboard(self, start_work: bool) -> None:
        """Let the dashboard answer from now on. ``start_work``: plan and write the first messages at once."""
        with self._lock:  # a double click must not start two
            if self.dashboard is not None:
                return
            dashboard = Dashboard(App(load_config(self.folder / "config.yaml")), scheduler=self.scheduler)
            dashboard.start()
            if start_work:
                dashboard.web.state.start_jobs(LOCAL_USER.email, ["plan", "prepare"])
            self.dashboard, self._inside = dashboard, dashboard.web

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._inside(scope, receive, send)

    def close(self) -> None:
        if self.dashboard is not None:
            self.dashboard.close()
