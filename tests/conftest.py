from __future__ import annotations

import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from marketing_agent.app import App
from marketing_agent.clock import FixedClock
from marketing_agent.config import load_config
from marketing_agent.db import ItemRow
from marketing_agent.models import ActionKind, Brief, Content, ItemStatus
from marketing_agent.repository import set_content

EXAMPLE = Path(__file__).resolve().parents[1] / "src" / "marketing_agent" / "examples" / "quickstart"
# Tuesday 2 March 2027, 10:00 in Berlin.
T0 = datetime(2027, 3, 2, 9, 0, tzinfo=UTC)


def deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MA_SECRET_KEY", "test-secret-key-0123456789")


@pytest.fixture
def make_project(tmp_path: Path):
    def _make(overrides: dict[str, Any] | None = None) -> Path:
        root = tmp_path / "project"
        if root.exists():
            shutil.rmtree(root)
        shutil.copytree(EXAMPLE, root)
        cfg = yaml.safe_load((root / "config.yaml").read_text())
        if overrides:
            cfg = deep_merge(cfg, overrides)
        (root / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True))
        return root / "config.yaml"

    return _make


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(T0)


@pytest.fixture
def make_app(make_project, clock: FixedClock):
    created: list[App] = []

    def _make(overrides: dict[str, Any] | None = None) -> App:
        app = App(load_config(make_project(overrides)), clock=clock)
        app.db.create_all()
        created.append(app)
        return app

    yield _make
    for app in created:
        app.close()


@pytest.fixture
def app(make_app) -> Iterator[App]:
    yield make_app()


def add_item(
    app: App,
    *,
    kind: ActionKind = ActionKind.SOCIAL_POST,
    channel: str = "linkedin",
    audience: str | None = None,
    language: str = "en",
    status: ItemStatus = ItemStatus.PENDING_APPROVAL,
    when: datetime | None = None,
    content: Content | None = None,
    source: str = "planner",
) -> str:
    with app.db.session() as session:
        item = ItemRow(
            kind=kind.value,
            channel=channel,
            audience=audience,
            language=language,
            status=status.value,
            autonomy=app.policy.autonomy_for(kind, channel).value,
            brief=Brief(intent="Test intent", source=source).model_dump(mode="json"),  # type: ignore[arg-type]
            scheduled_for=when or app.clock.now(),
        )
        set_content(item, content or Content(body="Try it: https://example.org/signup"))
        session.add(item)
        session.flush()
        return item.id
