"""One address for a project from its first day: the interview, then its dashboard."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from typer.testing import CliRunner

from marketing_agent.app import App
from marketing_agent.cli import app as cli
from marketing_agent.config import load_config
from marketing_agent.db import JobRunRow
from marketing_agent.errors import MarketingAgentError
from marketing_agent.onboarding.models import ModelChoice, OnboardingState
from marketing_agent.onboarding.project import create_project
from marketing_agent.onboarding.store import OnboardingStore
from marketing_agent.pipeline import Pipeline
from marketing_agent.scheduler import build_scheduler
from marketing_agent.serving import Dashboard, FrontDoor
from tests.onboarding_data import TODAY, csrf_of, make_state

URL = "http://127.0.0.1:8765"


def interviewed() -> OnboardingState:
    """The interview is over, and only the last page's button is left to press."""
    state = make_state()
    state.model = ModelChoice(provider="offline")
    state.understood = state.plan_agreed = state.retention_agreed = True
    return state


@pytest.fixture
def door(tmp_path: Path) -> Iterator[FrontDoor]:
    store = OnboardingStore(tmp_path / "proj")
    store.save(interviewed())
    door = FrontDoor(store.root, base_url=URL, scheduler=False, today=lambda: TODAY)
    yield door
    door.close()


def test_the_dashboard_takes_the_interviews_place_and_the_team_starts(
    door: FrontDoor, monkeypatch: pytest.MonkeyPatch
):
    started: list[Any] = []
    client = TestClient(door, base_url=URL)
    page = client.get("/")
    assert str(page.url) == f"{URL}/start" and door.dashboard is None

    monkeypatch.setattr(
        "marketing_agent.serving.Dashboard", lambda app, scheduler: _Watched(app, scheduler, started)
    )
    page = client.post("/start", data={"csrf": csrf_of(page.text), "action": "write"})
    assert page.status_code == 200 and str(page.url) == f"{URL}/"  # one address, now with the dashboard
    assert "KI Calendar" in page.text and "Plan" in page.text
    assert started == [["plan", "prepare"]]
    assert client.get("/team").status_code == 200

    first = door.dashboard
    door.open_dashboard(True)  # a double click
    assert door.dashboard is first and len(started) == 1


class _Watched(Dashboard):
    """A dashboard whose jobs are only noted down."""

    def __init__(self, app: App, scheduler: bool, started: list[Any]) -> None:
        super().__init__(app, scheduler=scheduler)
        self.web.state.start_jobs = lambda actor, names: started.append(names)


def test_a_project_that_is_there_already_opens_without_new_work(tmp_path: Path):
    store = OnboardingStore(tmp_path / "proj")
    create_project(interviewed(), store, today=TODAY, base_url=URL)
    door = FrontDoor(store.root, base_url=URL, scheduler=False)
    try:
        door.open_dashboard(False)
        assert door.dashboard is not None
        with door.dashboard.app.db.session() as session:
            assert session.scalar(select(func.count()).select_from(JobRunRow)) == 0
        assert "Nothing" in unescape(TestClient(door, base_url=URL).get("/").text)
    finally:
        door.close()


def test_a_project_that_does_not_load_leaves_the_interview_open(tmp_path: Path):
    door = FrontDoor(tmp_path, base_url=URL, scheduler=False)
    with pytest.raises(MarketingAgentError):
        door.open_dashboard(True)
    assert door.dashboard is None
    assert TestClient(door, base_url=URL).get("/").status_code == 200
    door.close()


def test_a_dashboard_runs_its_schedule_only_when_asked(make_project):
    config = make_project()
    running = Dashboard(App(load_config(config)), scheduler=True)
    running.start()
    assert running._scheduler is not None and running._scheduler.running
    running.close()
    assert not running._scheduler.running
    quiet = Dashboard(App(load_config(config)), scheduler=False)
    quiet.start()
    assert quiet._scheduler is None
    quiet.close()


def timetable(app: App) -> tuple[BackgroundScheduler, dict[str, datetime]]:
    scheduler = build_scheduler(Pipeline(app))
    scheduler.start(paused=True)
    return scheduler, {job.id: job.next_run_time for job in scheduler.get_jobs()}


def test_a_run_that_was_missed_is_made_up_for(make_app):
    app, now = make_app(), datetime.now(UTC)
    scheduler, due = timetable(app)
    assert min(due.values()) > now  # a new team has missed nothing: it starts at the regular times
    scheduler.shutdown()
    with app.db.session() as session:  # then the computer was off for a few nights
        session.add_all(JobRunRow(job=job, started_at=now - timedelta(days=3)) for job in ("plan", "publish"))
        session.add(JobRunRow(job="prepare", started_at=now))
    scheduler, due = timetable(app)
    assert due["signals"] < due["plan"] < now  # signals never ran, but the team has been at work since then
    assert due["publish"] < now < due["prepare"]
    scheduler.shutdown()


def test_what_failed_is_tried_again_within_the_hour(make_app, monkeypatch: pytest.MonkeyPatch):
    later = datetime.now(UTC) + timedelta(days=100)
    app = make_app({"schedule": {"plan": f"0 0 {later.day} {later.month} *"}})

    def fails(*_: Any) -> None:
        raise MarketingAgentError("the model does not answer")

    monkeypatch.setattr(Pipeline, "run_job", fails)
    scheduler, due = timetable(app)
    assert due["plan"] > datetime.now(UTC) + timedelta(days=98)
    scheduler.get_job("plan").func("plan")
    again = scheduler.get_job("plan").next_run_time - datetime.now(UTC)
    assert timedelta(minutes=55) < again <= timedelta(hours=1)
    scheduler.shutdown()


# --------------------------------------------------------------------------- the commands


def test_without_sign_in_both_commands_stay_on_this_computer(tmp_path: Path, make_project):
    for args in (["onboard", str(tmp_path / "new")], ["-c", str(make_project()), "serve"]):
        result = CliRunner().invoke(cli, [*args, "--host", "0.0.0.0"])  # noqa: S104 - must be refused
        assert result.exit_code == 1 and "localhost" in result.output
    assert not (tmp_path / "new").exists()


def test_onboard_opens_the_interview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    served: list[uvicorn.Config] = []
    monkeypatch.setattr(uvicorn.Server, "run", lambda self: served.append(self.config))
    result = CliRunner().invoke(cli, ["onboard", str(tmp_path / "new"), "--port", "9001", "--no-browser"])
    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:9001" in result.output
    assert (served[0].host, served[0].port) == ("127.0.0.1", 9001)
    page = TestClient(served[0].app, base_url="http://127.0.0.1:9001").get("/")  # type: ignore[arg-type]
    assert "What are we marketing?" in unescape(page.text)
