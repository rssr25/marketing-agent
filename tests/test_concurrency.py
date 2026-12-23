"""Two workers acting on the same item at once. Scheduler jobs, web requests and cron-run commands each use
their own session, so every status change is a compare-and-set: the later one fails instead of undoing the
earlier one. Each test opens a second session at the point where the real race window is."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from marketing_agent.db import AuditRow
from marketing_agent.errors import ApprovalError, LLMError
from marketing_agent.models import CheckReport, Content, Issue, ItemStatus, Severity
from marketing_agent.pipeline import Pipeline
from marketing_agent.repository import get_item, transition
from tests.conftest import T0, add_item


def _reject_elsewhere(app, item_id: str) -> None:
    with app.db.session() as other:
        app.approvals.reject(other, item_id, "someone", "not this one")


def test_edit_does_not_undo_a_send_that_started_meanwhile(app):
    item_id = add_item(app, status=ItemStatus.SCHEDULED, when=T0 + timedelta(hours=1))

    def check(row, content):  # the checks take a while (model review); the publisher claims the item
        with app.db.session() as other:
            assert transition(other, item_id, {ItemStatus.SCHEDULED}, ItemStatus.PUBLISHING)
        return CheckReport()

    with app.db.session() as session, pytest.raises(ApprovalError, match="changed in the meantime"):
        app.approvals.edit(session, item_id, "me", Content(body="Edited"), check)
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.status == ItemStatus.PUBLISHING.value
        assert row.content is not None and row.content["body"] != "Edited"


def test_reschedule_does_not_revive_an_item_rejected_meanwhile(app, monkeypatch):
    item_id = add_item(app, status=ItemStatus.FAILED, when=T0 - timedelta(hours=1))
    with app.db.session() as session:
        row = get_item(session, item_id)
        row.approved_by, row.approved_hash = "me", row.content_hash
    evaluate = app.policy.evaluate

    def evaluate_then_reject(*args, **kwargs):
        decision = evaluate(*args, **kwargs)
        _reject_elsewhere(app, item_id)
        return decision

    monkeypatch.setattr(app.policy, "evaluate", evaluate_then_reject)
    with app.db.session() as session, pytest.raises(ApprovalError, match="changed in the meantime"):
        app.approvals.reschedule(session, item_id, "me", T0 + timedelta(hours=2))
    with app.db.session() as session:
        assert get_item(session, item_id).status == ItemStatus.REJECTED.value


@pytest.mark.parametrize("checks_pass", [True, False])
def test_prepare_drops_the_draft_of_an_item_rejected_meanwhile(app, monkeypatch, checks_pass):
    item_id = add_item(app, status=ItemStatus.PLANNED, when=T0 + timedelta(hours=1))
    with app.db.session() as session:
        original_hash = get_item(session, item_id).content_hash
    pipeline = Pipeline(app)
    issues = [] if checks_pass else [Issue(code="x", severity=Severity.ERROR, message="still wrong")]
    state = {"checked": False, "rejected": False}

    def check(item, content):
        state["checked"] = True
        return CheckReport(issues=issues)

    def get_item_then_reject(session, wanted):  # a person rejects the item just as its draft is stored
        row = get_item(session, wanted)
        if state["checked"] and not state["rejected"]:
            state["rejected"] = True
            _reject_elsewhere(app, item_id)
        return row

    monkeypatch.setattr(pipeline.checker, "check", check)
    monkeypatch.setattr("marketing_agent.pipeline.get_item", get_item_then_reject)
    assert pipeline.prepare_one(item_id) is None
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.status == ItemStatus.REJECTED.value
        assert row.error == "not this one"
        assert row.content_hash == original_hash


def test_writer_failure_keeps_a_rejection_made_meanwhile(app, monkeypatch):
    item_id = add_item(app, status=ItemStatus.PLANNED, when=T0 + timedelta(minutes=5))
    pipeline = Pipeline(app)

    def draft(item, **kwargs):
        _reject_elsewhere(app, item_id)
        app.clock.advance(minutes=10)  # and its time passes meanwhile
        raise LLMError("model unavailable")

    monkeypatch.setattr(pipeline.writer, "draft", draft)
    assert pipeline.prepare().errors
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert row.status == ItemStatus.REJECTED.value
        assert row.error == "not this one"


def test_a_send_that_outlives_the_stuck_flag_is_reported(app, monkeypatch):
    item_id = add_item(app, status=ItemStatus.PENDING_APPROVAL, when=T0)
    with app.db.session() as session:
        app.approvals.approve(session, item_id, "me", get_item(session, item_id).content_hash or "")
    publisher = Pipeline(app).publisher
    send = publisher._send

    def slow_send(*args):  # another instance flags the item as stuck while this one is still sending
        result = send(*args)
        with app.db.session() as other:
            transition(other, item_id, {ItemStatus.PUBLISHING}, ItemStatus.NEEDS_ATTENTION, error="stuck")
        return result

    monkeypatch.setattr(publisher, "_send", slow_send)
    run = publisher.run()
    assert run.published == [] and run.flagged == [item_id]
    with app.db.session() as session:
        assert get_item(session, item_id).status == ItemStatus.NEEDS_ATTENTION.value
        events = {r.action: r for r in session.scalars(select(AuditRow).where(AuditRow.item_id == item_id))}
    assert "item.published" not in events
    conflict = events["publish.conflict"].details
    assert conflict["status"] == ItemStatus.NEEDS_ATTENTION.value and conflict["external_id"]


def test_item_status_changes_only_through_transition(app):
    item_id = add_item(app)
    with app.db.session() as session:
        row = get_item(session, item_id)
        with pytest.raises(RuntimeError, match="transition"):
            row.status = ItemStatus.SCHEDULED.value
