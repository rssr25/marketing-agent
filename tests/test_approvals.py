from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from marketing_agent.approvals import Signer
from marketing_agent.db import AuditRow, ItemRow
from marketing_agent.errors import ApprovalError
from marketing_agent.models import ActionKind, Autonomy, CheckReport, Content, Issue, ItemStatus, Severity
from marketing_agent.repository import get_item
from tests.conftest import T0, add_item

PROBLEM = Issue(code="too_long", severity=Severity.ERROR, message="It is too long.")
PASSWORD_AUTH = {
    "auth": {
        "mode": "password",
        "users": [
            {"email": "ana@example.org", "role": "approver", "password_hash": "x"},
            {"email": "viewer@example.org", "role": "viewer", "password_hash": "x"},
        ],
    },
    "approvals": {"rota": {"tue": "ana@example.org"}},
}


def _hash(app, item_id: str) -> str:
    with app.db.session() as session:
        return get_item(session, item_id).content_hash or ""


def test_signer_roundtrip_and_tamper():
    signer = Signer("a" * 20)
    token = signer.sign({"i": "x"}, ttl=timedelta(hours=1), now=T0)
    assert signer.verify(token, now=T0)["i"] == "x"
    with pytest.raises(ApprovalError, match="expired"):
        signer.verify(token, now=T0 + timedelta(hours=2))
    body, sig = token.split(".")
    with pytest.raises(ApprovalError, match="not valid"):
        signer.verify(body + "x." + sig, now=T0)
    with pytest.raises(ApprovalError, match="not valid"):
        Signer("b" * 20).verify(token, now=T0)


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        ("auto", ItemStatus.SCHEDULED),
        ("auto_with_veto", ItemStatus.SCHEDULED),
        ("one_tap", ItemStatus.PENDING_APPROVAL),
    ],
)
def test_submit_by_autonomy(make_app, level, expected):
    app = make_app({"policy": {"autonomy": {"social_post": level}}})
    item_id = add_item(app, status=ItemStatus.PLANNED, when=T0 + timedelta(hours=1))
    with app.db.session() as session:
        row = get_item(session, item_id)
        assert app.approvals.submit(session, row) == expected
        session.refresh(row)
        if level == "auto_with_veto":
            assert row.veto_deadline == T0 + timedelta(minutes=120)
            assert row.scheduled_for >= row.veto_deadline
        if level != "one_tap":
            assert row.approved_hash == row.content_hash


def test_approve_requires_matching_hash(app):
    item_id = add_item(app, when=T0 + timedelta(hours=1))
    with app.db.session() as session, pytest.raises(ApprovalError, match="changed after you read it"):
        app.approvals.approve(session, item_id, "someone", "deadbeef")
    with app.db.session() as session:
        status = app.approvals.approve(session, item_id, "someone", _hash(app, item_id))
    assert status == ItemStatus.SCHEDULED


def test_viewers_cannot_approve(make_app):
    app = make_app(PASSWORD_AUTH)
    item_id = add_item(app, when=T0 + timedelta(hours=1))
    with app.db.session() as session, pytest.raises(ApprovalError, match="may look at messages, not decide"):
        app.approvals.approve(session, item_id, "viewer@example.org", _hash(app, item_id))
    with app.db.session() as session:
        app.approvals.approve(session, item_id, "ana@example.org", _hash(app, item_id))


def test_rota_approver(make_app):
    app = make_app(PASSWORD_AUTH)
    assert app.approvals.approver_for(T0) == "ana@example.org"
    assert app.approvals.approver_for(T0 + timedelta(days=1)) is None


def test_outreach_is_handed_off(app):
    item_id = add_item(app, kind=ActionKind.OUTREACH, channel="outreach", when=T0)
    with app.db.session() as session:
        assert get_item(session, item_id).autonomy == Autonomy.DRAFT_ONLY.value
        status = app.approvals.approve(session, item_id, "me", _hash(app, item_id))
    assert status == ItemStatus.HANDED_OFF


def test_edit_clears_approval_and_rechecks(app):
    item_id = add_item(app, status=ItemStatus.PENDING_APPROVAL, when=T0 + timedelta(hours=1))
    with app.db.session() as session:
        app.approvals.approve(session, item_id, "me", _hash(app, item_id))

    def passing(row: ItemRow, content: Content) -> CheckReport:
        return CheckReport(issues=[])

    with app.db.session() as session:
        app.approvals.edit(session, item_id, "me", Content(body="New text"), passing)
        row = get_item(session, item_id)
        assert row.status == ItemStatus.PENDING_APPROVAL.value
        assert row.approved_hash is None


def _actions(app, item_id: str) -> list[str]:
    with app.db.session() as session:
        rows = session.scalars(select(AuditRow).where(AuditRow.item_id == item_id).order_by(AuditRow.id))
        return [row.action for row in rows]


def test_a_message_the_rules_would_send_can_be_stopped(make_app):
    app = make_app({"policy": {"autonomy": {"social_post": "auto_with_veto"}}})
    item_id = add_item(app, status=ItemStatus.PLANNED, when=T0 + timedelta(hours=1))
    with app.db.session() as session:
        app.approvals.submit(session, get_item(session, item_id))
    with app.db.session() as session:
        app.approvals.withdraw(session, item_id, "me", "not now")
        row = get_item(session, item_id)
        assert row.status == ItemStatus.PENDING_APPROVAL.value
        assert row.approved_by is None and row.veto_deadline is None
    assert _actions(app, item_id)[-1] == "item.vetoed"


def test_an_ok_can_be_taken_back_until_the_message_goes_out(app):
    item_id = add_item(app, when=T0 + timedelta(hours=1))
    with app.db.session() as session:
        app.approvals.approve(session, item_id, "me", _hash(app, item_id))
    with app.db.session() as session:
        app.approvals.withdraw(session, item_id, "me")
        row = get_item(session, item_id)
        assert row.status == ItemStatus.PENDING_APPROVAL.value
        assert row.approved_by is None and row.approved_hash is None and row.approved_at is None
    assert _actions(app, item_id)[-1] == "item.approval_withdrawn"
    with app.db.session() as session, pytest.raises(ApprovalError, match=r"waiting for an OK.*no OK to take"):
        app.approvals.withdraw(session, item_id, "me")


@pytest.mark.parametrize(
    ("content", "report", "expected"),
    [
        (True, CheckReport(), ItemStatus.PENDING_APPROVAL),
        (True, CheckReport(issues=[PROBLEM]), ItemStatus.NEEDS_ATTENTION),
        (False, None, ItemStatus.PLANNED),
    ],
)
def test_a_rejected_message_comes_back_where_it_belongs(app, content, report, expected):
    item_id = add_item(app, when=T0 + timedelta(hours=1))
    with app.db.session() as session:
        row = get_item(session, item_id)
        row.check_report = report.model_dump(mode="json") if report else None
        if not content:
            row.content = None
    with app.db.session() as session:
        app.approvals.reject(session, item_id, "me", "wrong week")
    with app.db.session() as session:
        assert app.approvals.restore(session, item_id, "me") == expected
        row = get_item(session, item_id)
        assert row.status == expected.value and row.error is None and row.approved_hash is None
    with app.db.session() as session, pytest.raises(ApprovalError, match="nothing to bring back"):
        app.approvals.restore(session, item_id, "me")


def test_asking_for_a_change_hands_the_draft_back_to_the_writer(app):
    item_id = add_item(app, when=T0 + timedelta(hours=1))
    with app.db.session() as session:
        app.approvals.approve(session, item_id, "me", _hash(app, item_id))
    with app.db.session() as session, pytest.raises(ApprovalError, match="say what should be different"):
        app.approvals.ask_for_change(session, item_id, "me", "  ")
    with app.db.session() as session:
        app.approvals.ask_for_change(session, item_id, "me", "shorter")
        row = get_item(session, item_id)
        assert row.status == ItemStatus.CHECK_FAILED.value  # the writer picks it up from there
        assert row.brief["asked"] == ["shorter"] and row.approved_hash is None
    # while the writer has it, a second wish would be lost
    with app.db.session() as session, pytest.raises(ApprovalError, match="cannot change it now"):
        app.approvals.ask_for_change(session, item_id, "me", "and funnier")


def test_cannot_approve_after_planned_time_passed(app):
    item_id = add_item(app, when=T0 - timedelta(hours=3))
    with app.db.session() as session, pytest.raises(ApprovalError, match="pick a new time"):
        app.approvals.approve(session, item_id, "me", _hash(app, item_id))
    with app.db.session() as session:
        app.approvals.reschedule(session, item_id, "me", T0 + timedelta(hours=2))
        app.approvals.approve(session, item_id, "me", _hash(app, item_id))


def test_approval_respects_caps_except_for_moments(app):
    add_item(app, status=ItemStatus.SCHEDULED, when=T0 + timedelta(minutes=30))
    blocked = add_item(app, when=T0 + timedelta(hours=1))
    with app.db.session() as session, pytest.raises(ApprovalError, match="cap reached"):
        app.approvals.approve(session, blocked, "me", _hash(app, blocked))
    moment = add_item(app, when=T0 + timedelta(hours=1), source="moment")
    with app.db.session() as session:
        assert app.approvals.approve(session, moment, "me", _hash(app, moment)) == ItemStatus.SCHEDULED


def test_reject(app):
    item_id = add_item(app)
    with app.db.session() as session:
        app.approvals.reject(session, item_id, "me", "off-topic")
        row = get_item(session, item_id)
        assert row.status == ItemStatus.REJECTED.value
        assert row.error == "off-topic"
