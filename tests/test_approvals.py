from __future__ import annotations

from datetime import timedelta

import pytest

from marketing_agent.approvals import Signer
from marketing_agent.db import ItemRow
from marketing_agent.errors import ApprovalError
from marketing_agent.models import ActionKind, Autonomy, CheckReport, Content, ItemStatus
from marketing_agent.repository import get_item
from tests.conftest import T0, add_item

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
    with app.db.session() as session, pytest.raises(ApprovalError, match="changed after you reviewed"):
        app.approvals.approve(session, item_id, "someone", "deadbeef")
    with app.db.session() as session:
        status = app.approvals.approve(session, item_id, "someone", _hash(app, item_id))
    assert status == ItemStatus.SCHEDULED


def test_viewers_cannot_approve(make_app):
    app = make_app(PASSWORD_AUTH)
    item_id = add_item(app, when=T0 + timedelta(hours=1))
    with app.db.session() as session, pytest.raises(ApprovalError, match="not allowed"):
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


def test_veto_returns_to_queue(make_app):
    app = make_app({"policy": {"autonomy": {"social_post": "auto_with_veto"}}})
    item_id = add_item(app, status=ItemStatus.PLANNED, when=T0 + timedelta(hours=1))
    with app.db.session() as session:
        app.approvals.submit(session, get_item(session, item_id))
    with app.db.session() as session:
        app.approvals.veto(session, item_id, "me", "not now")
        assert get_item(session, item_id).status == ItemStatus.PENDING_APPROVAL.value


def test_cannot_approve_after_planned_time_passed(app):
    item_id = add_item(app, when=T0 - timedelta(hours=3))
    with app.db.session() as session, pytest.raises(ApprovalError, match="reschedule"):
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
