from __future__ import annotations

import json
import threading
from datetime import date, timedelta
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import func, select
from typer.testing import CliRunner

from marketing_agent import audit
from marketing_agent.agents.analyst import Analyst
from marketing_agent.agents.scout import Scout, url_key
from marketing_agent.cli import app as cli
from marketing_agent.clock import computer_timezone
from marketing_agent.db import AuditRow, Base, CandidateRow, Database, ItemRow
from marketing_agent.models import ItemStatus, SignalPoint
from marketing_agent.registry import available
from marketing_agent.signals import upsert_points
from marketing_agent.skills import load_skill, skills_prompt
from tests.conftest import T0, add_item


@pytest.mark.parametrize(
    ("set_to", "read"), [("America/Lima", "America/Lima"), ("Mars/Base", "UTC"), (None, "UTC")]
)
def test_the_time_zone_of_this_computer(monkeypatch, set_to: str | None, read: str):
    monkeypatch.setattr("tzlocal.get_localzone_name", lambda: set_to)
    assert computer_timezone() == read


def test_migrations_match_models(tmp_path: Path):
    db = Database(f"sqlite:///{tmp_path / 'm.db'}")
    db.upgrade()
    with db.engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []
    db.dispose()


def test_concurrent_audit_writers_keep_one_chain(tmp_path: Path):
    # Scheduler jobs, web requests and cron-run commands append from separate sessions at the same time.
    db = Database(f"sqlite:///{tmp_path / 'a.db'}")
    db.create_all()

    def append(worker: int) -> None:
        for i in range(40):
            with db.session() as session:
                audit.record(session, f"worker-{worker}", "test.event", None, i=i)

    threads = [threading.Thread(target=append, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with db.session() as session:
        assert session.scalar(select(func.count()).select_from(AuditRow)) == 160
        assert audit.verify_chain(session) == (True, None)
    db.dispose()


def test_registry_lists_builtins():
    assert {"mailjet", "sendgrid", "brevo", "mailchimp", "smtp", "console"} <= set(available("email"))
    assert {"postiz", "linkedin", "bluesky", "mastodon", "instagram", "webhook"} <= set(available("social"))


def test_style_skill_loading(tmp_path: Path):
    folder = tmp_path / "antialgorithm"
    folder.mkdir()
    (folder / "SKILL.md").write_text(
        "---\nname: antialgorithm\ndescription: d\n---\n\n# Rule\nAvoid the default.\n"
    )
    skill = load_skill(folder)
    assert skill.name == "antialgorithm" and skill.instructions.startswith("# Rule")
    assert '<style_skill name="antialgorithm">' in skills_prompt([skill])


def test_scout_keeps_only_urls_from_results(make_app):
    scripted = json.dumps(
        {
            "candidates": [
                {
                    "name": "Portal",
                    "category": "listing",
                    "url": "https://www.portal.example/wettbewerbe/",
                    "relevance": 5,
                },
                {"name": "Invented", "category": "other", "url": "https://made-up.example/", "relevance": 4},
            ]
        }
    )
    app = make_app(
        {
            "scout": {
                "enabled": True,
                "queries": ["q"],
                "search": {
                    "type": "static",
                    "settings": {
                        "results": [
                            {
                                "title": "Portal",
                                "url": "https://portal.example/wettbewerbe",
                                "snippet": "List of competitions",
                            }
                        ]
                    },
                },
            },
            "llm": {
                "providers": {"offline": {"type": "fake", "options": {"responses": {"scout": [scripted]}}}}
            },
        }
    )
    run = Scout(app).run()
    assert run.results == 1 and len(run.added) == 1 and run.rejected == 1
    with app.db.session() as session:
        rows = list(session.scalars(select(CandidateRow)))
    assert rows[0].url_key == url_key("https://portal.example/wettbewerbe")


def test_analyst_writes_report(app):
    lacked = ("nobody said OK in time", "nobody said OK in time", "nobody gave it a picture in time")
    let_go = [add_item(app, status=ItemStatus.CANCELLED, when=T0 - timedelta(days=4)) for _ in lacked]
    with app.db.session() as session:
        for item_id, why in zip(let_go, lacked, strict=True):
            session.get_one(ItemRow, item_id).error = why
        upsert_points(
            session,
            "t",
            [
                SignalPoint("signups", date(2027, 2, 25), 10, {"referral_source": "newsletter"}),
                SignalPoint("signups", date(2027, 2, 18), 4, {"referral_source": "newsletter"}),
            ],
        )
    report = Analyst(app).run()
    assert "sign-ups" in report.body_markdown
    assert "- 2: nobody said OK in time\n- 1: nobody gave it a picture in time" in report.body_markdown
    assert "| sign-ups | 10 | 4 |" in report.body_markdown
    assert (app.cfg.data_dir / "reports" / f"report-{report.period_end.isoformat()}.md").exists()


def test_cli_init_and_doctor(tmp_path: Path, monkeypatch):
    runner = CliRunner()
    target = tmp_path / "proj"
    result = runner.invoke(cli, ["init", str(target)])
    assert result.exit_code == 0, result.output
    assert (target / "config.yaml").exists() and (target / ".env").exists()
    monkeypatch.delenv("MA_SECRET_KEY")
    result = runner.invoke(cli, ["-c", str(target / "config.yaml"), "doctor"])
    assert result.exit_code == 0, result.output
    assert "all checks passed" in result.output
    assert "retention   ok  (1 active program(s), templates go to product)" in result.output
    assert "channel     ok  product (console)" in result.output
    result = runner.invoke(cli, ["-c", str(target / "config.yaml"), "db", "upgrade"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(cli, ["-c", str(target / "config.yaml"), "run", "cycle"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(cli, ["-c", str(target / "config.yaml"), "items", "list"])
    assert result.exit_code == 0 and "pending_approval" in result.output
    result = runner.invoke(cli, ["-c", str(target / "config.yaml"), "audit-verify"])
    assert result.exit_code == 0 and "intact" in result.output


def test_the_check_opens_the_logo(make_project, respx_mock):
    logo = "https://example.org/logo.png"
    check = ["-c", str(make_project({"brand": {"logo_url": logo}})), "doctor", "--online"]
    respx_mock.get(logo).respond(200, content=b"\x89PNG")
    assert "logo        ok" in CliRunner().invoke(cli, check).output
    respx_mock.get(logo).respond(404)
    result = CliRunner().invoke(cli, check)
    assert result.exit_code == 1 and f"logo: This picture does not open (HTTP 404): {logo}" in result.output


def test_cli_version_needs_no_command():
    from marketing_agent import __version__

    result = CliRunner().invoke(cli, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == __version__


def test_cli_demo():
    result = CliRunner().invoke(cli, ["demo"])
    assert result.exit_code == 0, result.output
    assert '"published": 3' in result.output  # an email, a post and a retention message template
