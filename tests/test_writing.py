"""What the agents know when they write and check: enough for a true, timely and fresh text, and nothing the
team only said for planning."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from marketing_agent.agents import checker, planner, writer
from marketing_agent.app import App
from marketing_agent.models import ActionKind, Content, ItemStatus
from marketing_agent.pipeline import Pipeline
from marketing_agent.repository import get_item
from tests.conftest import T0, add_item

SECRET = "Six in ten people who sign up never write an invoice."
INSTAGRAM = {
    "channels": {
        "insta": {"kind": "social", "type": "console", "language": "en", "settings": {"network": "instagram"}}
    }
}


@pytest.fixture
def seen(monkeypatch) -> dict[str, list[str]]:
    """Everything each agent sent to its model."""
    sent: dict[str, list[str]] = {}
    for module in (writer, checker, planner):
        original = module.complete_json

        def spy(provider, *, system, user, _original=original, _name=module.__name__, **kwargs):
            sent.setdefault(_name.rsplit(".", 1)[-1], []).append(f"{system}\n{user}")
            return _original(provider, system=system, user=user, **kwargs)

        monkeypatch.setattr(module, "complete_json", spy)
    return sent


def context(prompt: str) -> dict:
    """The JSON block a prompt ends with."""
    return json.loads(prompt.rsplit("<context>", 1)[1].split("</context>", 1)[0])


def draft(app: App, item_id: str) -> Content:
    with app.db.session() as session:
        return writer.Writer(app).draft(get_item(session, item_id))


def test_a_personal_email_shows_nobody_a_tracking_link(app, seen):
    letter = add_item(app, kind=ActionKind.OUTREACH, channel="outreach")
    text = "[how it works](https://example.org/a) or https://example.org/b"
    with app.db.session() as session:
        tagged = writer.Writer(app).tag(get_item(session, letter), Content(body=text)).body
    assert tagged.startswith("[how it works](https://example.org/a?utm_source=outreach&")
    assert tagged.endswith(") or https://example.org/b")
    draft(app, letter)
    assert "as a Markdown link behind the words" in seen["writer"][0]


def test_only_the_planner_reads_what_is_internal(app, seen):
    root = app.cfg.knowledge_dir
    for folder, text in (("internal", SECRET), ("docs", "Invoices can carry a logo.")):
        (root / folder).mkdir(exist_ok=True)
        (root / folder / "note.md").write_text(text)
    app.refresh()
    pipeline = Pipeline(app)
    pipeline.run_job("plan")
    pipeline.run_job("prepare")
    assert all(SECRET in prompt for prompt in seen["planner"])
    assert seen["writer"] and seen["checker"]
    for prompt in seen["writer"] + seen["checker"]:
        assert SECRET not in prompt
        assert "Invoices can carry a logo." in prompt


def test_the_reason_for_a_message_stays_with_the_team(app, seen):
    item_id = add_item(app)
    with app.db.session() as session:
        row = get_item(session, item_id)
        row.brief = {**row.brief, "reason": SECRET, "angle": "The first invoice"}
    draft(app, item_id)
    with app.db.session() as session:
        checker.Checker(app).llm_review(get_item(session, item_id), Content(body="Write an invoice"))
    for name in ("writer", "checker"):
        (prompt,) = seen[name]
        assert "The first invoice" in prompt and SECRET not in prompt


def test_writer_and_checker_know_how_far_away_a_day_is(app, seen):
    app.kb.facts.dates["trade_fair"] = date(2027, 4, 10)
    app.kb.facts.facts.append("The office is closed on 5 March 2027.")
    item_id = add_item(app, when=T0 + timedelta(days=2))
    draft(app, item_id)
    with app.db.session() as session:
        checker.Checker(app).llm_review(get_item(session, item_id), Content(body="Write an invoice"))
    for name in ("writer", "checker"):
        item = context(seen[name][0])["item"]
        assert item["goes_out"] == "Thursday 4 March 2027, 10:00"
        assert item["days_seen_from_then"]["Saturday 10 April 2027"] == "in 37 days (trade fair)"
        assert item["days_seen_from_then"]["Friday 5 March 2027"] == "tomorrow (5 March 2027)"


def test_a_message_that_goes_out_on_many_days_has_no_day(app, seen):
    Pipeline(app).run_job("plan")
    with app.db.session() as session:
        row = session.query(planner.ItemRow).filter_by(kind=ActionKind.RETENTION_MESSAGE.value).first()
        row_id = row.id
    draft(app, row_id)
    with app.db.session() as session:
        checker.Checker(app).llm_review(get_item(session, row_id), Content(body="Hello"))
    for name in ("writer", "checker"):
        assert "goes_out" not in seen[name][-1]


def test_the_writer_sees_what_the_same_people_got_before(app, seen):
    def said(text: str, days: int, **kwargs) -> None:
        add_item(app, content=Content(body=text), when=T0 + timedelta(days=days), **kwargs)

    said("Five days ago", -5, status=ItemStatus.PUBLISHED)
    said("Yesterday", -1)
    said("Last autumn", -120, status=ItemStatus.PUBLISHED)
    said("Turned down", -2, status=ItemStatus.REJECTED)
    said("Comes later", 3)
    said("Gestern", -1, language="de")
    draft(app, add_item(app))
    earlier = context(seen["writer"][0])["earlier_messages"]
    assert [e["text"] for e in earlier] == ["Yesterday", "Five days ago"]
    assert earlier[0]["when"] == "Monday 01 March"


def test_a_post_where_links_do_not_work_gets_none(make_app, seen):
    app = make_app(INSTAGRAM)
    item_id = add_item(app, channel="insta")
    with app.db.session() as session:
        row = get_item(session, item_id)
        row.brief = {**row.brief, "cta_link": "signup"}
    assert "http" not in draft(app, item_id).body
    (prompt,) = seen["writer"]
    assert "Nobody can tap a link in a post on Instagram" in prompt
    assert context(prompt)["item"]["cta_url"] is None


def test_a_picture_idea_is_a_note_for_the_team(app):
    plain = Content(body="Write an invoice")
    noted = plain.model_copy(update={"picture_idea": "Hands on a laptop beside a cup of tea"})
    assert noted.canonical_hash() == plain.canonical_hash()  # it does not go out, so an OK does not cover it
