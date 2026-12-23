from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from marketing_agent import audit
from marketing_agent.config import QuietHours
from marketing_agent.db import AuditRow, ItemRow
from marketing_agent.errors import ApprovalError, TransientAdapterError
from marketing_agent.models import ActionKind, CheckReport, Content, ItemStatus, SignalPoint
from marketing_agent.pipeline import Pipeline, acquire_lock, release_lock
from marketing_agent.repository import PAUSE_KEY, get_item, set_content, set_setting
from marketing_agent.season import Moment
from marketing_agent.signals import upsert_points
from tests.conftest import T0, add_item


def approve_all(app) -> list[str]:
    with app.db.session() as session:
        pending = list(
            session.scalars(select(ItemRow).where(ItemRow.status == ItemStatus.PENDING_APPROVAL.value))
        )
        for item in pending:
            item.scheduled_for = app.clock.now()
        session.flush()
        for item in pending:
            app.approvals.approve(session, item.id, "me", item.content_hash or "")
        return [i.id for i in pending]


def test_full_cycle_offline(app):
    pipeline = Pipeline(app)
    plan = pipeline.run_job("plan")
    assert plan["created"] == 3  # an email, a post and the quickstart's retention message template
    prepared = pipeline.run_job("prepare")
    assert prepared["submitted"] == 3
    ids = approve_all(app)
    published = pipeline.run_job("publish")
    assert published["published"] == 3
    outbox = app.cfg.data_dir / "outbox"
    files = sorted(p.name for p in outbox.iterdir())
    assert any(f.endswith(".eml") for f in files) and any(f.endswith(".json") for f in files)
    handed = [json.loads(p.read_text()) for p in outbox.glob("product-*.json")]
    assert [h["template"] for h in handed] == ["first-invoice/day-3/en"]
    assert "{{ first_name }}" in handed[0]["body"] and "utm_" not in handed[0]["body"]
    with app.db.session() as session:
        for item_id in ids:
            assert get_item(session, item_id).status == ItemStatus.PUBLISHED.value
        ok, bad = audit.verify_chain(session)
        assert ok, bad
        actions = {r.action for r in session.scalars(select(AuditRow))}
    assert {"item.planned", "item.drafted", "item.submitted", "item.approved", "item.published"} <= actions


def test_planner_respects_weekly_budget(app):
    pipeline = Pipeline(app)
    pipeline.run_job("plan")
    second = pipeline.run_job("plan")
    assert second["created"] <= 1  # one social slot left at most, email budget (1/week) used


def test_publisher_refuses_changed_content(app):
    item_id = add_item(app, status=ItemStatus.PENDING_APPROVAL, when=T0 + timedelta(minutes=5))
    with app.db.session() as session:
        row = get_item(session, item_id)
        app.approvals.approve(session, item_id, "me", row.content_hash or "")
        row = get_item(session, item_id)
        set_content(row, Content(body="Sneaky change https://example.org/"))
    app.clock.advance(minutes=10)
    run = Pipeline(app).publisher.run()
    assert run.flagged == [item_id]
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.status == ItemStatus.NEEDS_ATTENTION.value
        assert "changed after it was approved" in (row.error or "")


def test_kill_switch(app):
    item_id = add_item(app, status=ItemStatus.PENDING_APPROVAL, when=T0)
    with app.db.session() as session:
        app.approvals.approve(session, item_id, "me", get_item(session, item_id).content_hash or "")
        set_setting(session, PAUSE_KEY, True, actor="test")
    run = Pipeline(app).publisher.run()
    assert run.paused and not run.published
    with app.db.session() as session:
        assert get_item(session, item_id).status == ItemStatus.SCHEDULED.value


def test_publish_is_claimed_once(app):
    item_id = add_item(app, status=ItemStatus.PENDING_APPROVAL, when=T0)
    with app.db.session() as session:
        app.approvals.approve(session, item_id, "me", get_item(session, item_id).content_hash or "")
    publisher = Pipeline(app).publisher
    publisher.publish_one(item_id)
    publisher.publish_one(item_id)  # second call finds it no longer scheduled
    outbox = list((app.cfg.data_dir / "outbox").glob(f"*{item_id}*"))
    assert len(outbox) == 1


def test_transient_failure_retries_then_fails(app, monkeypatch):
    item_id = add_item(app, status=ItemStatus.PENDING_APPROVAL, when=T0)
    with app.db.session() as session:
        app.approvals.approve(session, item_id, "me", get_item(session, item_id).content_hash or "")
    channel = app.social_channel("linkedin")

    def boom(*args, **kwargs):
        raise TransientAdapterError("HTTP 503")

    monkeypatch.setattr(channel, "publish", boom)
    publisher = Pipeline(app).publisher
    for attempt in range(1, 4):
        run = publisher.run()
        with app.db.session() as session:
            row = get_item(session, item_id)
        if attempt < 3:
            assert run.retrying == [item_id]
            assert row.status == ItemStatus.SCHEDULED.value
            app.clock.set(row.next_attempt_at)
        else:
            assert run.failed == [item_id]
            assert row.status == ItemStatus.FAILED.value


def test_stuck_publishing_is_flagged(app):
    item_id = add_item(app, status=ItemStatus.PUBLISHING, when=T0)
    with app.db.session() as session:
        get_item(session, item_id).updated_at = T0 - timedelta(hours=1)
    run = Pipeline(app).publisher.run()
    assert run.flagged == [item_id]


def test_moments_are_created_once(app):
    app.season.moments.append(
        Moment(
            id="launch",
            date=date(2027, 3, 5),
            title="Launch",
            brief="We launch",
            channels=["linkedin", "bluesky"],
            cta_link="signup",
        )
    )
    pipeline = Pipeline(app)
    first = pipeline.planner.run()
    assert len(first.created) >= 2
    with app.db.session() as session:
        keys = set(session.scalars(select(ItemRow.dedupe_key).where(ItemRow.dedupe_key.like("moment:%"))))
    assert keys == {"moment:launch:linkedin:-:en", "moment:launch:bluesky:-:en"}
    pipeline.planner.run()
    with app.db.session() as session:
        count = len(list(session.scalars(select(ItemRow.id).where(ItemRow.dedupe_key.like("moment:%")))))
    assert count == 2


def test_trigger_fires_on_signal(app):
    with app.db.session() as session:
        upsert_points(
            session, "test", [SignalPoint("signups", date(2027, 3, 1), 2, {"referral_source": "x"})]
        )
    result = Pipeline(app).planner.run()
    with app.db.session() as session:
        rows = list(session.scalars(select(ItemRow).where(ItemRow.dedupe_key.like("trigger:slow-week:%"))))
    assert len(rows) == 1
    assert "signups = 2" in rows[0].brief["reason"]
    assert result.created


def test_signals_import_from_csv(app):
    counts = Pipeline(app).pull_signals()
    assert counts == {"signups": 0}  # sample data is from Dec 2026, outside the 28-day lookback
    app.clock.set(datetime(2026, 12, 10, 9, tzinfo=UTC))
    assert Pipeline(app).pull_signals() == {"signups": 4}


def test_failed_checks_end_in_needs_attention(make_app):
    bad = json.dumps({"text": "TODO write this https://evil.example.com", "hashtags": [], "asset_ids": []})
    app = make_app(
        {"llm": {"providers": {"offline": {"type": "fake", "options": {"responses": {"writer": [bad] * 3}}}}}}
    )
    item_id = add_item(
        app, status=ItemStatus.PLANNED, when=T0 + timedelta(hours=1), content=Content(body="x")
    )
    status = Pipeline(app).prepare_one(item_id)
    assert status == ItemStatus.NEEDS_ATTENTION
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.rewrite_count == 2
        assert {"placeholder", "unknown_link"} <= {i["code"] for i in row.check_report["issues"]}


def objection(quote: str, severity: str = "error") -> dict[str, str]:
    return {"quote": quote, "why": "no such prize", "severity": severity, "code": "unsupported_claim"}


def replies(texts: list[str], reviews: list[list[dict[str, str]]]) -> dict[str, Any]:
    """Settings in which the writer sends these texts and the model review answers with these objections."""
    responses = {
        "writer": [json.dumps({"text": text}) for text in texts],
        "checker": [json.dumps({"issues": found}) for found in reviews],
    }
    return {"llm": {"providers": {"offline": {"type": "fake", "options": {"responses": responses}}}}}


def prepared(app, **kw: Any) -> ItemRow:
    """A planned post for LinkedIn after the writer and the checker have been at it."""
    item_id = add_item(app, status=ItemStatus.PLANNED, when=T0 + timedelta(days=1), **kw)
    Pipeline(app).prepare_one(item_id)
    with app.db.session() as session:
        return get_item(session, item_id)


def test_the_text_is_put_right_before_a_person_has_to_help(make_app):
    """The missing picture is for a person, the claim is not: they should find only the first."""
    insta = {"kind": "social", "type": "console", "language": "en", "settings": {"network": "instagram"}}
    app = make_app(
        {"channels": {"insta": insta}, **replies(["Win a car", "Write invoices"], [[objection("Win")], []])}
    )
    item_id = add_item(app, channel="insta", status=ItemStatus.PLANNED, when=T0 + timedelta(days=1))
    assert Pipeline(app).prepare_one(item_id) == ItemStatus.NEEDS_ATTENTION
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.rewrite_count == 1
        assert row.content["body"] == "Write invoices"
        assert [i["code"] for i in row.check_report["issues"]] == ["media_required"]


def test_what_the_model_still_doubts_is_for_the_person_to_decide(make_app):
    app = make_app(replies(["Win a car"] * 3, [[objection("Win a car")]] * 3))
    row = prepared(app)
    assert row.status == ItemStatus.PENDING_APPROVAL.value and row.rewrite_count == 2
    report = CheckReport.model_validate(row.check_report)
    assert [i.message for i in report.doubts] == ["no such prize"] and not report.blocking
    with app.db.session() as session:
        said = session.scalars(select(AuditRow).where(AuditRow.action == "item.drafted")).one()
        assert (said.details["errors"], said.details["doubts"]) == (0, 1)


@pytest.mark.parametrize("level", ["auto", "auto_with_veto"])
def test_nothing_the_model_doubts_goes_out_by_itself(make_app, level: str):
    settings = {"policy": {"autonomy": {"social_post": level}}}
    doubted = prepared(make_app(settings | replies(["Win a car"] * 3, [[objection("Win a car")]] * 3)))
    assert doubted.status == ItemStatus.PENDING_APPROVAL.value
    clean = prepared(make_app(settings | replies(["Write invoices"], [[]])))
    assert clean.status == ItemStatus.SCHEDULED.value
    unread = prepared(make_app(settings | replies(["Write invoices"], [["no review"]] * 3)))  # type: ignore[list-item]
    assert [i["code"] for i in unread.check_report["issues"]] == ["review_unavailable"]
    assert unread.status == ItemStatus.PENDING_APPROVAL.value


def test_a_rewrite_that_is_worse_is_not_kept(make_app):
    found = [[objection("Win"), objection("car")], [objection("Win")], [objection("Win"), objection("car")]]
    row = prepared(make_app(replies(["Win a red car", "Win a car", "Win a blue car"], found)))
    assert row.content["body"] == "Win a car" and row.rewrite_count == 2
    broken = ["Win a car", "Win one: https://evil.example.com", "Win one: https://evil.example.com"]
    row = prepared(make_app(replies(broken, [[objection("Win a car")]])))
    assert row.content["body"] == "Win a car" and row.status == ItemStatus.PENDING_APPROVAL.value


def test_a_problem_only_a_person_can_fix_is_not_rewritten(app):
    app.kb.facts.organization.imprint_url = None
    item_id = add_item(
        app,
        kind=ActionKind.EMAIL_CAMPAIGN,
        channel="newsletter",
        audience="customers",
        status=ItemStatus.PLANNED,
        when=T0 + timedelta(days=1),
    )
    assert Pipeline(app).prepare_one(item_id) == ItemStatus.NEEDS_ATTENTION
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.rewrite_count == 0
        assert row.error == (
            "a person has to fix this first: Every email has to say who sends it. "
            "Add organization.imprint_url to facts.yaml."
        )
        said = session.scalars(select(AuditRow).where(AuditRow.action == "item.check_failed")).one()
        assert said.item_id == item_id and "organization.imprint_url" in said.details["reasons"][0]


def test_lock(app):
    assert acquire_lock(app.db, "job:x", "a", timedelta(minutes=5))
    assert not acquire_lock(app.db, "job:x", "b", timedelta(minutes=5))
    release_lock(app.db, "job:x", "a")
    assert acquire_lock(app.db, "job:x", "b", timedelta(minutes=5))


def test_no_first_draft_for_a_day_that_has_passed(app):
    def add(status: ItemStatus, when: datetime) -> str:
        item_id = add_item(app, status=status, when=when)
        with app.db.session() as session:
            session.get_one(ItemRow, item_id).content = None
        return item_id

    add(ItemStatus.PLANNED, T0 - timedelta(hours=1))
    ahead = add(ItemStatus.PLANNED, T0 + timedelta(hours=1))
    asked_for = add(ItemStatus.CHECK_FAILED, T0 - timedelta(hours=1))
    assert set(Pipeline(app).prepare().submitted) == {ahead, asked_for}


def test_unknown_job(app):
    with pytest.raises(ValueError):
        Pipeline(app).run_job("nope")


def test_send_test_email(app):
    item_id = add_item(
        app,
        kind=ActionKind.EMAIL_CAMPAIGN,
        channel="newsletter",
        audience="customers",
        content=Content(subject="Hi", body="Hello https://example.org/"),
    )
    Pipeline(app).publisher.send_test(item_id, ["me@example.org"], "me@example.org")
    tests = list((app.cfg.data_dir / "outbox").glob("newsletter-test-*.eml"))
    assert len(tests) == 1
    raw = tests[0].read_text()
    assert "[TEST] Hi" in raw and "/unsubscribe/preview" in raw


def approved(app, when: datetime) -> str:
    item_id = add_item(app, when=when)
    with app.db.session() as session:
        app.approvals.approve(session, item_id, "me", get_item(session, item_id).content_hash or "")
    return item_id


def test_quiet_hours_defer_without_using_an_attempt(app):
    item_id = approved(app, T0)  # 10:00 in Berlin
    app.cfg.policy.quiet_hours = QuietHours(start=time(12), end=time(14))
    app.clock.set(datetime(2027, 3, 2, 11, 30, tzinfo=UTC))  # 12:30
    run = Pipeline(app).publisher.run()
    assert run.deferred == [item_id]
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.status == ItemStatus.SCHEDULED.value and row.publish_attempts == 0
        assert row.scheduled_for.astimezone(app.tz).hour == 14


def test_a_few_minutes_late_is_on_time(app):
    last_minute = datetime(2027, 3, 2, 19, 58, tzinfo=UTC)  # 20:58 in Berlin, and quiet from 21:00 on
    item_id = approved(app, last_minute)
    app.clock.set(last_minute + timedelta(minutes=5))
    assert Pipeline(app).publisher.run().published == [item_id]


@pytest.mark.parametrize("now", [T0 + timedelta(days=2), T0 + timedelta(hours=12)], ids=["days", "night"])
def test_what_misses_its_day_waits_for_a_new_time(app, now):
    item_id = approved(app, T0 + timedelta(minutes=5))
    app.clock.set(now)  # the computer was off, or sending was paused
    publisher = Pipeline(app).publisher
    run = publisher.run()
    assert run.missed == [item_id] and not run.published and not run.flagged
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.status == ItemStatus.PENDING_APPROVAL.value
        assert row.approved_by is None and row.publish_attempts == 0
        content_hash = row.content_hash or ""
        with pytest.raises(ApprovalError, match="pick a new time"):
            app.approvals.approve(session, item_id, "me", content_hash)
        app.approvals.reschedule(session, item_id, "me", T0 + timedelta(days=3))
        app.approvals.approve(session, item_id, "me", content_hash)
    app.clock.set(T0 + timedelta(days=3))
    assert publisher.run().published == [item_id]
