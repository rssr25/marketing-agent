"""Retention message templates: retention.yaml, planning, writing and checking, approval, and the hand-off to
the product."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select

from marketing_agent.app import App
from marketing_agent.channels.base import AdapterContext, build_channel
from marketing_agent.config import load_config
from marketing_agent.db import ItemRow
from marketing_agent.errors import ConfigError
from marketing_agent.models import ActionKind, Brief, CheckReport, Content, ItemStatus
from marketing_agent.notify import headline
from marketing_agent.pipeline import Pipeline
from marketing_agent.repository import get_item, set_content
from marketing_agent.retention import RetentionPlan, load_retention, spec_for
from marketing_agent.web.app import create_app
from tests.conftest import T0


@pytest.fixture
def open_app(clock):
    """An app for a project folder the test changed first (make_app would copy the example afresh)."""
    opened: list[App] = []

    def _open(config: Path) -> App:
        app = App(load_config(config), clock=clock)
        app.db.create_all()
        opened.append(app)
        return app

    yield _open
    for app in opened:
        app.close()


def program(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "first-invoice",
        "name": "First invoice",
        "audience": "customers",
        "channel": "email",
        "trigger": "3 days after signing up, no invoice sent",
        "variables": [{"name": "first_name", "means": "the first name they gave", "example": "Sam"}],
        "messages": [{"id": "day-3", "when": "day 3", "says": "How to send the first invoice"}],
    }
    return {**base, **changes}


def write_plan(config: Path, *programs: dict[str, Any], **top: Any) -> Path:
    path = config.parent / "retention.yaml"
    data = {
        "hand_off": "product",
        "audiences": {"customers": {"minors": False}, "children": {"minors": True}},
        "programs": list(programs),
        **top,
    }
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def load(path: Path, **kwargs: Any) -> RetentionPlan:
    defaults: dict[str, Any] = {
        "languages": ["en", "de"],
        "channels": {"product": "product", "mail": "email"},
    }
    return load_retention(path, **{**defaults, **kwargs})


def items(app) -> list[ItemRow]:
    with app.db.session() as session:
        rows = list(
            session.scalars(
                select(ItemRow)
                .where(ItemRow.kind == ActionKind.RETENTION_MESSAGE.value)
                .order_by(ItemRow.created_at, ItemRow.id)
            )
        )
        session.expunge_all()
        return rows


def template_item(
    app,
    *,
    channel: str = "email",
    body: str = "Hi {{ first_name }}",
    subject: str | None = "Hi",
    minors: bool = False,
    variables: list[dict[str, str]] | None = None,
    **email: str,
) -> str:
    """A retention template waiting for approval; ``email`` sets headline, cta_label, cta_url, footer_note."""
    plan = RetentionPlan.model_validate(
        {
            "audiences": {"people": {"minors": minors}},
            "programs": [
                program(
                    audience="people",
                    channel="in_app" if minors else channel,
                    variables=variables
                    if variables is not None
                    else [{"name": "first_name", "means": "first name", "example": "Sam"}],
                )
            ],
        }
    )
    app.retention = plan  # the program as retention.yaml would have it
    spec = spec_for(plan, plan.programs[0], plan.programs[0].messages[0], email_subject_max=90)
    if minors:
        spec = spec.model_copy(update={"channel": channel})  # as if retention.yaml had been bypassed
    with app.db.session() as session:
        row = ItemRow(
            kind=ActionKind.RETENTION_MESSAGE.value,
            channel="product",
            audience="people",
            language="en",
            status=ItemStatus.PENDING_APPROVAL.value,
            autonomy="one_tap",
            brief=Brief(
                intent=spec.says, source="retention", ref=spec.key, template=spec.model_dump(mode="json")
            ).model_dump(mode="json"),
            scheduled_for=T0,
        )
        set_content(row, Content(subject=subject, body=body, **email))
        row.check_report = CheckReport(content_hash=row.content_hash).model_dump(mode="json")
        session.add(row)
        session.flush()
        return row.id


# --------------------------------------------------------------------------- retention.yaml


def test_the_quickstart_programs_load(app):
    assert [p.id for p in app.retention.active()] == ["first-invoice"]
    assert app.retention.hand_off == "product"


def test_email_push_or_sms_never_go_to_children(make_project):
    path = write_plan(make_project(), program(audience="children", channel="push"))
    with pytest.raises(ConfigError, match="children under 16; only in_app"):
        load(path)
    path = write_plan(make_project(), program(audience="children", channel="in_app"))
    assert load(path).programs[0].channel == "in_app"


def test_every_audience_says_whether_it_includes_children(make_project):
    path = write_plan(make_project(), program(), audiences={"customers": {"name": "Customers"}})
    with pytest.raises(ConfigError, match="minors"):
        load(path)


@pytest.mark.parametrize(
    ("changes", "top", "kwargs", "message"),
    [
        ({"audience": "parents"}, {}, {}, "audience 'parents' is not under audiences"),
        ({}, {"hand_off": "mail"}, {}, "hand_off 'mail' is not an enabled channel of kind 'product'"),
        ({}, {"hand_off": None}, {}, "hand_off must name the product channel"),
        ({"languages": ["fr"]}, {}, {}, r"languages \['fr'\] are not in project.languages"),
        ({"cta_link": "nowhere"}, {}, {"links": ["home"]}, "cta_link 'nowhere' is not in facts.links"),
        ({"id": "First Invoice"}, {}, {}, "must be lowercase letters"),
        ({"messages": []}, {}, {}, "at least 1 item"),
        (
            {"variables": [{"name": "First-Name", "means": "x", "example": "y"}]},
            {},
            {},
            "variable 'First-Name'",
        ),
    ],
)
def test_retention_file_mistakes_are_refused(make_project, changes, top, kwargs, message):
    path = write_plan(make_project(), program(**changes), **top)
    with pytest.raises(ConfigError, match=message):
        load(path, **kwargs)


def test_a_switched_off_program_needs_no_product_channel(make_project):
    path = write_plan(make_project(), program(active=False), hand_off=None)
    assert load(path, channels={}).active() == []


def test_season_plans_cannot_post_to_the_product_channel(make_project, open_app):
    config = make_project()
    season = yaml.safe_load((config.parent / "season.yaml").read_text())
    season["phases"][0]["channels"].append("product")
    (config.parent / "season.yaml").write_text(yaml.safe_dump(season))
    with pytest.raises(ConfigError, match=r"unknown or disabled channels \(email or social\): \['product'\]"):
        open_app(config)


# --------------------------------------------------------------------------- planning


def test_each_message_and_language_becomes_one_template(make_project, open_app):
    config = make_project()
    write_plan(
        config,
        program(languages=["en", "de"]),
        program(
            id="tenth-invoice", messages=[{"id": "done", "when": "after ten invoices", "says": "Thanks"}]
        ),
    )
    app = open_app(config)
    planner = Pipeline(app).planner
    planner.run()
    rows = items(app)
    assert sorted(r.dedupe_key.rsplit(":", 1)[0] for r in rows if r.dedupe_key) == [
        "retention:first-invoice:day-3:de",
        "retention:first-invoice:day-3:en",
        "retention:tenth-invoice:done:en",
    ]
    row = next(r for r in rows if r.language == "de")
    assert (row.channel, row.audience, row.autonomy, row.status) == (
        "product",
        "customers",
        "one_tap",
        "planned",
    )
    assert row.brief["source"] == "retention" and row.brief["ref"] == "first-invoice/day-3"
    assert row.brief["template"]["variables"][0]["name"] == "first_name"
    assert planner.run().created == []  # nothing new
    assert len(items(app)) == 3


def test_a_changed_program_replaces_its_unapproved_drafts(make_project, open_app):
    config = make_project()
    write_plan(config, program())
    app = open_app(config)
    planner = Pipeline(app).planner
    planner.run()
    (old,) = items(app)
    write_plan(config, program(messages=[{"id": "day-3", "when": "day 3", "says": "Something else"}]))
    app.retention = load_retention(
        config.parent / "retention.yaml", languages=["en", "de"], channels={"product": "product"}
    )
    result = planner.run()
    assert result.cancelled == [old.id]
    with app.db.session() as session:
        cancelled = get_item(session, old.id)
        assert cancelled.status == ItemStatus.CANCELLED.value and cancelled.dedupe_key is None
        assert "retention.yaml no longer asks for this version" in (cancelled.error or "")
    assert [r.brief["intent"] for r in items(app) if r.status == "planned"] == ["Something else"]

    # Switched off: its draft is cancelled. Switched on again: drafted again.
    write_plan(config, program(active=False, messages=[{"id": "day-3", "when": "day 3", "says": "Back"}]))
    app.retention = load_retention(config.parent / "retention.yaml", languages=["en"], channels={})
    assert len(planner.run().cancelled) == 1
    assert not [r for r in items(app) if r.status == "planned"]
    write_plan(config, program(messages=[{"id": "day-3", "when": "day 3", "says": "Something else"}]))
    app.retention = load_retention(
        config.parent / "retention.yaml", languages=["en"], channels={"product": "product"}
    )
    planner.run()
    assert [r.brief["intent"] for r in items(app) if r.status == "planned"] == ["Something else"]


def test_a_handed_off_template_is_not_drafted_again(app):
    pipeline = Pipeline(app)
    pipeline.run_job("plan")
    pipeline.run_job("prepare")
    (row,) = items(app)
    app.clock.advance(days=3)  # approving long after it was planned is fine: it has no send time
    with app.db.session() as session:
        app.approvals.approve(session, row.id, "me", row.content_hash or "")
    assert pipeline.run_job("publish")["published"] >= 1
    pipeline.run_job("plan")
    assert [r.status for r in items(app)] == ["published"]


# --------------------------------------------------------------------------- writing and checking


def test_the_writer_keeps_variables_and_adds_no_utm_tags(app):
    pipeline = Pipeline(app)
    pipeline.run_job("plan")
    pipeline.run_job("prepare")
    (row,) = items(app)
    assert row.status == ItemStatus.PENDING_APPROVAL.value, row.check_report
    assert row.content and "{{ first_name }}" in row.content["body"]
    # An email's call to action is its button, and a template's link carries no UTM tags.
    assert row.content["cta_url"] == "https://example.org/first-invoice" and row.content["cta_label"]
    assert "utm_" not in row.content["body"] and row.content["footer_note"]


def check(app, item_id: str) -> list[str]:
    pipeline = Pipeline(app)
    with app.db.session() as session:
        row = get_item(session, item_id)
        content = Content.model_validate(row.content)
        session.expunge(row)
    report = pipeline.checker.check(row, content, use_llm=False, verify_links=False)
    return [f"{i.severity}:{i.code}:{i.message}" for i in report.issues]


def test_variables_the_product_cannot_fill_are_errors(app):
    found = check(app, template_item(app, body="Hi {{ first_name }}, {{ business_name }} [insert link]"))
    assert any(
        "unknown_variable:Your product cannot fill in business_name. It fills in only first_name." in f
        for f in found
    )
    assert any(f.startswith("error:placeholder") for f in found)  # the bracket is caught as before
    assert len([f for f in found if ":unknown_variable:" in f]) == 1  # first_name is declared


def test_lengths_count_the_examples_and_dates_ignore_them(app):
    long_name = [{"name": "first_name", "means": "first name", "example": "S" * 160}]
    found = check(
        app, template_item(app, channel="push", subject=None, body="Hi {{ first_name }}", variables=long_name)
    )
    assert any(
        f.startswith("error:too_long:The text has 163 characters with the examples filled in") for f in found
    )
    dated = [{"name": "closes_on", "means": "the day the door closes", "example": "24 December 2031"}]
    found = check(
        app,
        template_item(
            app, channel="in_app", subject=None, body="Open until {{ closes_on }}.", variables=dated
        ),
    )
    assert not any("unknown_date" in f for f in found)
    found = check(
        app, template_item(app, channel="in_app", subject=None, body="Open until 24 December 2031.")
    )
    assert any("unknown_date" in f for f in found)


def test_channel_rules_for_templates(app):
    found = check(app, template_item(app, channel="sms", subject="Title", body="Hi {{ first_name }}"))
    assert any(f.startswith("error:title:An SMS has no title") for f in found)
    found = check(app, template_item(app, channel="push", subject=None, body="**Hi** {{ first_name }}"))
    assert any(f.startswith("warning:markdown") for f in found)
    found = check(app, template_item(app, channel="email", subject=None, body="Hi {{ first_name }}"))
    assert any(f.startswith("error:subject_missing") for f in found)
    found = check(
        app, template_item(app, channel="in_app", subject=None, body="Write to me at ana@private.example")
    )
    assert any(f.startswith("error:personal_data") for f in found)


def test_the_checker_and_the_publisher_refuse_direct_messages_to_children(app):
    item_id = template_item(app, channel="push", subject=None, body="Hi {{ first_name }}", minors=True)
    assert any(f.startswith("error:minors") for f in check(app, item_id))
    with app.db.session() as session:
        row = get_item(session, item_id)
        app.approvals.approve(session, item_id, "me", row.content_hash or "")
    run = Pipeline(app).publisher.run()
    assert run.flagged == [item_id]
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.status == ItemStatus.NEEDS_ATTENTION.value
        assert "never handed to the product" in (row.error or "")


# --------------------------------------------------------------------------- hand-off


def approved(app, **kwargs: Any) -> str:
    item_id = template_item(app, **kwargs)
    with app.db.session() as session:
        row = get_item(session, item_id)
        app.approvals.approve(session, item_id, "me", row.content_hash or "")
    return item_id


def test_the_webhook_hands_off_a_signed_template(make_app, respx_mock):
    app = make_app(
        {
            "channels": {
                "product": {"type": "webhook", "settings": {"url": "https://app.example/t", "secret": "s3"}}
            }
        }
    )
    route = respx_mock.post("https://app.example/t").respond(json={"id": "tpl-1"})
    item_id = approved(app, body="Hi {{ first_name }}")
    run = Pipeline(app).publisher.run()
    assert run.published == [item_id]
    request = route.calls[0].request
    assert request.headers["x-marketing-agent-signature"] == (
        "sha256=" + hmac.new(b"s3", request.content, hashlib.sha256).hexdigest()
    )
    payload = json.loads(request.content)
    assert request.headers["idempotency-key"] == f"{item_id}:{payload['version']}"
    assert payload["event"] == "retention_template.approved" and payload["schema"] == 1
    assert payload["template"] == "first-invoice/day-3/en"
    assert payload["body"] == "Hi {{ first_name }}" and payload["body_format"] == "markdown"
    assert payload["program"]["holdout_percent"] == 10
    assert [v["name"] for v in payload["variables"]] == ["first_name", "unsubscribe_url"]
    # The finished email: variables stay for the product, and the footer links to the person's own
    # unsubscribe page.
    assert "Hi {{ first_name }}" in payload["html"] and 'href="{{ unsubscribe_url }}"' in payload["html"]
    assert payload["text"].startswith("Hi {{ first_name }}") and "{{ unsubscribe_url }}" in payload["text"]
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert (row.status, row.external_id) == ("published", "tpl-1")
        assert payload["version"] == row.content_hash


def test_a_failing_webhook_is_retried(make_app, respx_mock):
    app = make_app(
        {"channels": {"product": {"type": "webhook", "settings": {"url": "https://app.example/t"}}}}
    )
    respx_mock.post("https://app.example/t").respond(503)
    item_id = approved(app)
    run = Pipeline(app).publisher.run()
    assert run.retrying == [item_id]


def test_the_file_channel_replaces_the_previous_version(make_app, tmp_path):
    folder = tmp_path / "templates"
    app = make_app({"channels": {"product": {"type": "file", "settings": {"path": str(folder)}}}})
    first = approved(app, body="Hi {{ first_name }}")
    Pipeline(app).publisher.run()
    target = folder / "first-invoice" / "day-3.en.json"
    assert json.loads(target.read_text())["body"] == "Hi {{ first_name }}"
    second = approved(app, body="Hello {{ first_name }}")
    Pipeline(app).publisher.run()
    assert json.loads(target.read_text())["body"] == "Hello {{ first_name }}"
    assert [p.name for p in target.parent.iterdir()] == ["day-3.en.json"]  # no temporary files left
    with app.db.session() as session:
        assert {get_item(session, i).status for i in (first, second)} == {"published"}


def test_the_file_channel_refuses_keys_that_leave_its_folder(app, tmp_path):
    from marketing_agent.channels.product import FileProductChannel

    app.cfg.channels["product"].type = "file"
    app.cfg.channels["product"].settings = {"path": str(tmp_path)}
    channel = build_channel(app.cfg, "product", AdapterContext(cfg=app.cfg, clock=app.clock))
    assert isinstance(channel, FileProductChannel)
    with pytest.raises(ConfigError, match="unexpected template key"):
        channel.hand_off({"template": "../../etc/x"}, item_id="i")


def test_retention_templates_are_not_counted_as_sign_up_sources(app):
    from marketing_agent.measurement import results

    item_id = approved(app)
    Pipeline(app).publisher.run()
    with app.db.session() as session:
        data = results(
            session, app.cfg, app.tz, "quickstart", start=T0.date(), end=T0.date() + timedelta(days=1)
        )
    assert item_id not in json.dumps(data.for_prompt())


# --------------------------------------------------------------------------- people


def test_the_item_page_shows_the_template_as_one_person_sees_it(app):
    item_id = template_item(app, channel="push", subject="For {{ first_name }}", body="Hi {{ first_name }}!")
    client = TestClient(create_app(app), base_url="http://127.0.0.1:8765")
    page = client.get(f"/items/{item_id}").text
    assert "Push notification from your product" in client.get("/").text
    assert "What one person sees on their phone" in page
    assert "Hi Sam!" in page and "For Sam" in page  # the examples stand in for the variables
    assert "{{ first_name }}" in page and "first name" in page  # and the facts say what fills them
    assert "OK, give it to the product" in page and "Your product sends it:" in page
    assert "/reschedule" not in page  # the product decides when, not a calendar
    assert "Hi {{ first_name }}!" in client.get(f"/items/{item_id}?edit=1").text


def test_notifications_say_the_template_went_to_the_product(app):
    item_id = template_item(app, channel="push", subject="For {{ first_name }}", body="Hi {{ first_name }}!")
    with app.db.session() as session:
        summary = app.summary(get_item(session, item_id))
    assert (
        headline("pending_approval", summary) == "Push notification from your product in English needs an OK"
    )
    assert (
        headline("published", summary)
        == "Push notification from your product in English is with your product now"
    )
    assert (summary.title, summary.preview) == ("For Sam", "Hi Sam!")  # as one person sees it


def test_a_failed_hand_off_can_be_tried_again(make_app, respx_mock):
    app = make_app(
        {"channels": {"product": {"type": "webhook", "settings": {"url": "https://app.example/t"}}}}
    )
    route = respx_mock.post("https://app.example/t")
    route.side_effect = [
        httpx.Response(400, json={"error": "unknown program"}),
        httpx.Response(200, json={"id": "tpl-2"}),
    ]
    item_id = approved(app)
    assert Pipeline(app).publisher.run().failed == [item_id]
    client = TestClient(create_app(app), base_url="http://127.0.0.1:8765", follow_redirects=False)
    page = client.get(f"/items/{item_id}").text
    assert "This email from your product did not go out" in " ".join(page.split())
    assert f'action="/items/{item_id}/retry"' in page and "Try again" in page
    csrf = page.split('name="csrf" value="')[1].split('"')[0]
    response = client.post(f"/items/{item_id}/retry", data={"csrf": csrf})
    assert response.status_code == 303
    app.clock.advance(minutes=1)
    assert Pipeline(app).publisher.run().published == [item_id]
    with app.db.session() as session:
        assert get_item(session, item_id).external_id == "tpl-2"


def test_push_templates_carry_no_link(make_project, open_app):
    config = make_project()
    write_plan(config, program(channel="push", cta_link="first_invoice"))
    app = open_app(config)
    Pipeline(app).planner.run()
    (row,) = items(app)
    assert row.brief["cta_link"] is None


def test_the_publisher_holds_back_a_template_whose_program_changed(app):
    item_id = approved(app, body="Hi {{ first_name }}")
    changed = app.retention.model_copy(deep=True)
    changed.programs[0].holdout_percent = 20
    app.retention = changed
    assert Pipeline(app).publisher.run().flagged == [item_id]
    with app.db.session() as session:
        assert "changed this program after the template was drafted" in (
            get_item(session, item_id).error or ""
        )
    item_id = approved(app, body="Hi {{ first_name }}")
    switched_off = app.retention.model_copy(deep=True)
    switched_off.programs[0].active = False
    app.retention = switched_off
    assert Pipeline(app).publisher.run().flagged == [item_id]
    with app.db.session() as session:
        assert "no longer runs this program" in (get_item(session, item_id).error or "")


def test_an_email_template_goes_to_the_product_as_a_finished_email(make_app, tmp_path):
    folder = tmp_path / "templates"
    app = make_app({"channels": {"product": {"type": "file", "settings": {"path": str(folder)}}}})
    approved(
        app,
        body="Hi {{ first_name }},\n\nyour first invoice is almost written.",
        headline="Your first invoice",
        cta_label="Write the first invoice",
        cta_url="https://example.org/first-invoice",
        sign_off="Questions, {{ first_name }}? Just reply.",
        footer_note="You get this email because you opened an account.",
    )
    Pipeline(app).publisher.run()
    payload = json.loads((folder / "first-invoice" / "day-3.en.json").read_text())
    assert payload["cta"] == {"label": "Write the first invoice", "url": "https://example.org/first-invoice"}
    html = payload["html"]
    assert ">Your first invoice</h1>" in html and "Hi {{ first_name }}," in html
    assert 'href="https://example.org/first-invoice"' in html and "Write the first invoice</a>" in html
    assert "You get this email because you opened an account." in html
    assert "Write the first invoice: https://example.org/first-invoice" in payload["text"]
    assert payload["sign_off"] == "Questions, {{ first_name }}? Just reply."
    assert "Questions, {{ first_name }}? Just reply." in payload["text"]


def test_the_item_page_shows_an_email_template_as_it_lands(app):
    item_id = template_item(
        app,
        subject="A plan for {{ first_name }}",
        body="Hi {{ first_name }}",
        headline="Start today",
        cta_label="Write the invoice",
        cta_url="https://example.org/first-invoice",
    )
    client = TestClient(create_app(app), base_url="http://127.0.0.1:8765")
    page = client.get(f"/items/{item_id}").text
    assert 'class="inbox"' in page and "A plan for Sam" in page  # the inbox line, examples filled in
    assert 'name="width-' in page and ">Phone</label>" in page
    frame = re.search(r'srcdoc="([^"]*)"', page)
    assert (
        frame
        and "Hi Sam" in html.unescape(frame.group(1))
        and "Write the invoice" in html.unescape(frame.group(1))
    )
    assert "The same email as plain text" in page
    form = client.get(f"/items/{item_id}?edit=1").text
    assert 'name="cta_label" value="Write the invoice"' in form and 'name="footer_note"' in form


def test_a_button_needs_a_label(app):
    found = check(
        app, template_item(app, body="Hi {{ first_name }}", cta_url="https://example.org/first-invoice")
    )
    assert any(f.startswith("warning:button_label") for f in found)
