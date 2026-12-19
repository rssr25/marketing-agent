from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from marketing_agent.db import ContactRow
from marketing_agent.models import ItemStatus
from marketing_agent.repository import get_item
from marketing_agent.web.app import create_app
from marketing_agent.web.auth import hash_password, verify_password
from tests.conftest import T0, add_item

PASSWORD = "correct horse battery"


@pytest.fixture
def web_app(make_app):
    app = make_app(
        {
            "auth": {
                "mode": "password",
                "users": [
                    {
                        "email": "ana@example.org",
                        "name": "Ana",
                        "role": "approver",
                        "password_hash": hash_password(PASSWORD),
                        "slack_user_id": "U1",
                    },
                    {"email": "vic@example.org", "role": "viewer", "password_hash": hash_password(PASSWORD)},
                ],
            },
            "approvals": {
                "rota": {"tue": "ana@example.org"},
                "notifiers": {
                    "slack": {
                        "type": "slack",
                        "settings": {"bot_token": "xoxb", "channel": "#a", "signing_secret": "shh"},
                        "events": [],
                    },
                },
            },
        }
    )
    return app


@pytest.fixture
def client(web_app):
    return TestClient(create_app(web_app), follow_redirects=False)


def csrf_of(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, "no csrf token on page"
    return match.group(1)


def login(client, email="ana@example.org"):
    page = client.get("/login")
    response = client.post(
        "/login", data={"email": email, "password": PASSWORD, "csrf": csrf_of(page.text), "next": "/"}
    )
    assert response.status_code == 303, response.text


def test_password_hashing():
    stored = hash_password("s3cret-password")
    assert verify_password("s3cret-password", stored)
    assert not verify_password("wrong", stored)
    assert not verify_password("x", None)


def test_requires_login_and_sets_security_headers(client):
    response = client.get("/")
    assert response.status_code == 303 and response.headers["location"].startswith("/login")
    page = client.get("/login")
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors" not in page.headers["content-security-policy"]  # X-Frame-Options covers framing
    assert page.headers["x-frame-options"] == "DENY"


def test_wrong_password(client):
    page = client.get("/login")
    response = client.post(
        "/login", data={"email": "ana@example.org", "password": "nope", "csrf": csrf_of(page.text)}
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/items/abc?x=1", "/items/abc?x=1"),
        ("//evil.example/", "/"),
        ("/\\evil.example/", "/"),
        ("https://evil.example/", "/"),
    ],
)
def test_login_redirects_only_within_the_dashboard(client, target, expected):
    page = client.get("/login", params={"next": target})
    response = client.post(
        "/login",
        data={"email": "ana@example.org", "password": PASSWORD, "csrf": csrf_of(page.text), "next": target},
    )
    assert response.status_code == 303 and response.headers["location"] == expected


def test_csrf_is_enforced(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    response = client.post(f"/items/{item_id}/reject", data={"reason": "x", "csrf": "forged"})
    assert response.status_code == 400


def test_approve_from_dashboard(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    page = client.get(f"/items/{item_id}")
    assert page.status_code == 200 and "Approve" in page.text
    with web_app.db.session() as session:
        content_hash = get_item(session, item_id).content_hash
    response = client.post(
        f"/items/{item_id}/approve", data={"content_hash": content_hash, "csrf": csrf_of(page.text)}
    )
    assert response.status_code == 303
    with web_app.db.session() as session:
        assert get_item(session, item_id).status == ItemStatus.SCHEDULED.value
    assert client.get("/").status_code == 200


def test_viewer_cannot_approve(client, web_app):
    login(client, "vic@example.org")
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    page = client.get(f"/items/{item_id}")
    assert f"/items/{item_id}/approve" not in page.text
    with web_app.db.session() as session:
        content_hash = get_item(session, item_id).content_hash
    response = client.post(
        f"/items/{item_id}/approve", data={"content_hash": content_hash, "csrf": csrf_of(page.text)}
    )
    assert response.status_code == 403


def test_signed_link_needs_a_post(client, web_app):
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    with web_app.db.session() as session:
        links = web_app.approvals.links(get_item(session, item_id), "ana@example.org")
    path = links.approve_url.replace(web_app.cfg.project.public_base_url, "")
    page = client.get(path)
    assert page.status_code == 200 and "Approve this" in page.text
    with web_app.db.session() as session:
        assert get_item(session, item_id).status == ItemStatus.PENDING_APPROVAL.value  # GET changed nothing
    response = client.post(path)
    assert response.status_code == 200 and "Approved" in response.text
    with web_app.db.session() as session:
        row = get_item(session, item_id)
        assert row.status == ItemStatus.SCHEDULED.value and row.approved_by == "ana@example.org"


def test_stale_link_after_edit(client, web_app):
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    with web_app.db.session() as session:
        links = web_app.approvals.links(get_item(session, item_id), "ana@example.org")
        get_item(session, item_id).content_hash = "changed"
    path = links.approve_url.replace(web_app.cfg.project.public_base_url, "")
    assert "out of date" in client.get(path).text
    assert client.post(path).status_code == 400


def test_edit_reruns_checks(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    page = client.get(f"/items/{item_id}")
    client.post(
        f"/items/{item_id}/edit", data={"body": "Visit https://evil.example.com", "csrf": csrf_of(page.text)}
    )
    with web_app.db.session() as session:
        row = get_item(session, item_id)
    assert row.status == ItemStatus.NEEDS_ATTENTION.value
    assert any(i["code"] == "unknown_link" for i in row.check_report["issues"])
    client.post(
        f"/items/{item_id}/edit",
        data={"body": "Register: https://example.org/register", "csrf": csrf_of(page.text)},
    )
    with web_app.db.session() as session:
        row = get_item(session, item_id)
    assert row.status == ItemStatus.PENDING_APPROVAL.value
    assert "utm_source=linkedin" in row.content["body"]


def test_pause_and_resume_roles(client, web_app):
    login(client)
    page = client.get("/")
    assert client.post("/pause", data={"csrf": csrf_of(page.text)}).status_code == 303
    assert web_app.paused()
    assert (
        client.post("/resume", data={"csrf": csrf_of(page.text)}).status_code == 403
    )  # approvers cannot resume


def test_pages_render(client, web_app):
    login(client)
    add_item(web_app, when=T0 + timedelta(hours=1))
    for path in (
        "/",
        "/calendar",
        "/candidates",
        "/candidates?status=all",
        "/signals",
        "/reports",
        "/audit",
        "/jobs",
    ):
        assert client.get(path).status_code == 200, path


def test_unsubscribe(client, web_app):
    with web_app.db.session() as session:
        session.add(
            ContactRow(
                email="t@x.org",
                audience="teachers",
                consent_at=datetime(2027, 1, 1, tzinfo=UTC),
                unsubscribe_token="tok123",
            )
        )
    assert "Stop receiving" in client.get("/unsubscribe/tok123").text
    assert "unsubscribed" in client.post("/unsubscribe/tok123").text
    with web_app.db.session() as session:
        assert session.query(ContactRow).filter_by(email="t@x.org").one().unsubscribed_at is not None


def _slack_request(client, payload: dict, secret: str = "shh", ts: int | None = None):  # noqa: S107
    body = urlencode({"payload": json.dumps(payload)}).encode()
    ts = ts or int(time.time())
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    return client.post(
        "/webhooks/slack",
        content=body,
        headers={
            "X-Slack-Request-Timestamp": str(ts),
            "X-Slack-Signature": sig,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )


def test_slack_buttons(client, web_app):
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    with web_app.db.session() as session:
        token = web_app.approvals.token(get_item(session, item_id), "approve", None)
    payload = {"user": {"id": "U1"}, "actions": [{"action_id": "ma_approve", "value": token}]}
    assert _slack_request(client, payload, secret="wrong").status_code == 401
    assert _slack_request(client, payload, ts=int(time.time()) - 1000).status_code == 401
    response = _slack_request(client, payload)
    assert response.status_code == 200 and "Approved by Ana" in response.json()["text"]
    with web_app.db.session() as session:
        assert get_item(session, item_id).approved_by == "ana@example.org"
    unknown = _slack_request(
        client, {"user": {"id": "U9"}, "actions": [{"action_id": "ma_approve", "value": token}]}
    )
    assert "not linked" in unknown.json()["text"]


def test_healthz(client):
    assert client.get("/healthz").json()["status"] == "ok"


def test_notification_links_require_sign_in(client, web_app):
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    with web_app.db.session() as session:
        links = web_app.approvals.links(get_item(session, item_id))
    path = links.approve_url.replace(web_app.cfg.project.public_base_url, "")
    response = client.get(path)
    assert response.status_code == 303 and response.headers["location"].startswith("/login")
    assert client.post(path).status_code == 401
    login(client)
    assert client.post(path).status_code == 200
    with web_app.db.session() as session:
        assert get_item(session, item_id).approved_by == "ana@example.org"


def test_dashboard_without_sign_in_answers_only_localhost(app):
    web = create_app(app)
    assert TestClient(web, base_url="http://attacker.example").get("/healthz").status_code == 400
    assert TestClient(web, base_url="http://127.0.0.1:8765").get("/healthz").status_code == 200
    assert TestClient(web, base_url="http://[::1]:8765").get("/healthz").status_code == 200
