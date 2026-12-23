from __future__ import annotations

import hashlib
import hmac
import html
import json
import re
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from marketing_agent.app import App
from marketing_agent.db import ContactRow, JobRunRow
from marketing_agent.knowledge import Asset
from marketing_agent.models import ActionKind, Content, ItemStatus
from marketing_agent.pipeline import Pipeline
from marketing_agent.repository import get_item
from marketing_agent.web.app import create_app
from marketing_agent.web.auth import hash_password, verify_password
from marketing_agent.web.views import Views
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


def csrf_of(page: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', page)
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


def stored(web_app, item_id):
    with web_app.db.session() as session:
        item = get_item(session, item_id)
        session.expunge(item)
    return item


def press(client, item_id, action, **data):
    """Send one of the forms of a message's page."""
    token = csrf_of(client.get(f"/items/{item_id}").text)
    return client.post(f"/items/{item_id}/{action}", data={"csrf": token, **data})


def said(client, path="/"):
    """What a page tells the person after they did something, and the button that takes it back."""
    page = html.unescape(client.get(path).text)
    told = re.search(r'<div class="told( wrong)?" role="status">\s*<p>(.*?)</p>(.*?)</div>', page, re.DOTALL)
    assert told, "the page says nothing about what happened"
    undo = re.search(r'action="([^"]+)"', told[3])
    return told[2], undo[1] if undo else None


def test_an_ok_from_the_dashboard_can_be_taken_back(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    today = client.get("/").text
    assert "1 message needs your OK" in today and "OK, send it" in today
    response = press(client, item_id, "approve", content_hash=stored(web_app, item_id).content_hash)
    assert response.status_code == 303 and response.headers["location"] == "/"
    assert stored(web_app, item_id).status == ItemStatus.SCHEDULED.value
    told, undo = said(client)
    assert told == "OK. \u201cTry it\u201d goes out today, 11:00."  # the link is left out
    assert undo == f"/items/{item_id}/withdraw"
    assert "Nothing needs you now" in client.get("/").text
    assert "This LinkedIn post goes out today, 11:00" in client.get(f"/items/{item_id}").text
    assert press(client, item_id, "withdraw").status_code == 303
    assert stored(web_app, item_id).status == ItemStatus.PENDING_APPROVAL.value
    press(client, item_id, "withdraw")  # nothing left to take back: say so on the message's own page
    told, _ = said(client, f"/items/{item_id}")
    assert told == "This message is waiting for an OK, so there is no OK to take back"


def test_a_post_names_no_audience_key(client, web_app):
    login(client)
    item_id = add_item(web_app, audience="backend_teams", when=T0 + timedelta(hours=1))
    assert "backend_teams" not in client.get(f"/items/{item_id}").text


def test_what_goes_out_next_is_decided_first(web_app):
    later = add_item(web_app, when=T0 + timedelta(days=3))
    template = add_item(web_app, kind=ActionKind.RETENTION_MESSAGE, channel="product", when=T0)
    today = add_item(web_app, when=T0 + timedelta(hours=5))
    missed = add_item(web_app, when=T0 - timedelta(days=1))
    broken = add_item(web_app, when=T0 + timedelta(hours=1), status=ItemStatus.NEEDS_ATTENTION)
    with web_app.db.session() as session:
        desk = Views(web_app).desk(session)
    assert [item.id for item in desk] == [today, template, later, missed, broken]


def test_what_was_let_go_is_listed_and_can_come_back(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 - timedelta(days=4))
    add_item(web_app, when=T0 + timedelta(days=1), status=ItemStatus.SCHEDULED)
    Pipeline(web_app).planner.run()
    _, let_go = client.get("/").text.split("Let go: their day passed")
    assert f'href="/items/{item_id}"' in let_go and "nobody said OK in time" in let_go
    page = client.get(f"/items/{item_id}").text
    assert "This LinkedIn post was let go: nobody said OK in time" in page and "Bring it back" in page
    press(client, item_id, "restore")
    assert "has passed. Send it on" in client.get(f"/items/{item_id}").text


def test_a_message_that_moves_to_another_day_is_read_again(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    press(client, item_id, "reschedule", when="2027-03-02T15:00")
    assert said(client, f"/items/{item_id}")[0] == "Moved to today, 15:00."
    press(client, item_id, "reschedule", when="2027-03-04T15:00")
    told = "Moved to Thu 4 Mar, 15:00. It was written for Tuesday: do its words still fit?"
    assert said(client, f"/items/{item_id}")[0] == told


def test_a_post_the_team_cannot_put_up_goes_to_a_person(make_app):
    app = make_app({"policy": {"channel_autonomy": {"linkedin": "draft_only"}}})
    client = TestClient(create_app(app), base_url="http://localhost", follow_redirects=False)
    idea = Content(body="Four ways to start", picture_idea="A hand that turns the first page")
    item_id = add_item(app, when=T0 + timedelta(hours=1), content=idea)
    page = client.get(f"/items/{item_id}").text
    assert "OK, I&#39;ll post it myself" in page and "Trial run" not in page
    assert "No picture yet" in page and "A hand that turns the first page" in page
    press(client, item_id, "approve", content_hash=stored(app, item_id).content_hash)
    assert stored(app, item_id).status == ItemStatus.HANDED_OFF.value
    page = client.get(f"/items/{item_id}").text
    assert "This LinkedIn post is yours to post" in page and f'data-copy="words-{item_id}"' in page
    assert "your team writes, one of you posts" in client.get("/team").text


def test_a_personal_email_leaves_with_its_link_behind_words(client, web_app):
    login(client)
    link = "https://example.org/clinics?utm_source=outreach&utm_content=ab12"
    letter = Content(
        subject="Two hours",
        recipient="ana@clinic.example",
        body=f"Hello,\n[how it works]({link})\n\nBest,\nJo",
    )
    item_id = add_item(web_app, kind=ActionKind.OUTREACH, channel="outreach", content=letter)
    press(client, item_id, "approve", content_hash=stored(web_app, item_id).content_hash)
    page = html.unescape(client.get(f"/items/{item_id}").text)
    assert f'Hello,<br />\n<a href="{link}">how it works</a>' in page.replace("&amp;", "&")
    plain = "Hello,\nhow it works (https://example.org/clinics)\n\nBest,\nJo"
    assert f'<pre id="plain-{item_id}" hidden>{plain}</pre>' in page
    assert f'data-copy="words-{item_id}" data-plain="plain-{item_id}"' in page
    assert f"mailto:ana%40clinic.example?subject=Two%20hours&body={quote(plain)}" in page


def test_a_no_can_be_taken_back(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    press(client, item_id, "reject", reason="Wrong week")
    told, undo = said(client)
    assert "will not go out. The planner takes your reason into account." in told
    assert undo == f"/items/{item_id}/restore"
    press(client, item_id, "restore")
    assert stored(web_app, item_id).status == ItemStatus.PENDING_APPROVAL.value


def test_a_late_ok_comes_with_a_new_time(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 - timedelta(hours=3))
    page = client.get(f"/items/{item_id}").text
    assert "has passed. Send it on" in page
    suggested = re.search(r'name="when" value="([^"]+)"', page)[1]  # type: ignore[index]
    assert suggested == "2027-03-03T07:00"  # the planned time of day, on the next day it can still be kept
    content_hash = stored(web_app, item_id).content_hash
    press(client, item_id, "approve", content_hash=content_hash, when=suggested)
    row = stored(web_app, item_id)
    assert row.status == ItemStatus.SCHEDULED.value
    assert row.scheduled_for == datetime(2027, 3, 3, 6, 0, tzinfo=UTC)


def test_the_writer_changes_a_message_as_asked(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    before = stored(web_app, item_id).content_hash
    press(client, item_id, "ask", wish="Shorter, please")
    row = stored(web_app, item_id)
    assert row.status == ItemStatus.PENDING_APPROVAL.value and row.content_hash != before
    assert row.brief["asked"] == ["Shorter, please"]
    page = client.get(f"/items/{item_id}").text
    assert "asked for a change: Shorter, please" in page and "This LinkedIn post needs your OK" in page


def test_a_message_being_written_shows_it_and_follows_along(client, web_app):
    login(client)
    item_id = add_item(web_app, status=ItemStatus.CHECK_FAILED, when=T0 + timedelta(hours=1))
    page = client.get(f"/items/{item_id}").text
    assert "This LinkedIn post is being written again" in page
    assert "data-follow" in page and f"/items/{item_id}/write" in page
    press(client, item_id, "write")
    assert stored(web_app, item_id).status == ItemStatus.PENDING_APPROVAL.value


def test_what_a_person_confirms_joins_the_facts(client, web_app):
    login(client)
    body = "Data Privacy Day is on 28 January 2028. https://example.org/signup"
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    press(client, item_id, "edit", body=body)
    assert stored(web_app, item_id).status == ItemStatus.NEEDS_ATTENTION.value
    page = html.unescape(client.get(f"/items/{item_id}").text)
    assert "It says '28 January 2028'" in page and "It is true" in page
    press(client, item_id, "remember", fact="Data Privacy Day is on\n28 January 2028.")
    assert stored(web_app, item_id).status == ItemStatus.PENDING_APPROVAL.value
    claims = (web_app.cfg.knowledge_dir / "claims.md").read_text(encoding="utf-8")
    assert claims.endswith(
        '- "An invoice in about two minutes."\n- Data Privacy Day is on 28 January 2028.\n'
    )
    assert "added to your facts: Data Privacy Day is on 28 January 2028." in client.get("/log").text


def with_doubts(app: App, *doubts: str, **kw: Any) -> str:
    """A message to which the model review objects."""
    item_id = add_item(app, when=T0 + timedelta(hours=1), **kw)
    issues = [
        {"code": "unsupported_claim", "severity": "error", "message": text, "source": "llm"}
        for text in doubts
    ]
    with app.db.session() as session:
        get_item(session, item_id).check_report = {"issues": issues, "content_hash": ""}
    return item_id


def test_what_the_model_objects_to_stands_beside_the_ok(client, web_app):
    login(client)
    item_id = with_doubts(web_app, "Your facts do not say that it is free.")
    page = html.unescape(client.get(f"/items/{item_id}").text)
    assert "This LinkedIn post needs your OK" in page
    assert page.index("Your facts do not say that it is free.") < page.index("OK, send it")
    assert "The checker can be mistaken." in page and "It is true" in page
    press(client, item_id, "approve", content_hash=stored(web_app, item_id).content_hash)
    assert stored(web_app, item_id).status == ItemStatus.SCHEDULED.value


def test_a_viewer_reads_the_doubts_and_is_told_nothing_to_do(client, web_app):
    login(client, "vic@example.org")
    page = html.unescape(client.get(f"/items/{with_doubts(web_app, 'Is it free?')}").text)
    assert "Is it free?" in page and "say OK" not in page and "It is true" not in page


def test_the_preview_of_an_edit_saves_nothing(client, web_app):
    login(client)
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    before = stored(web_app, item_id).content_hash
    response = press(client, item_id, "preview", body="Half a sent", hashtags="STEM")
    assert response.status_code == 200 and "Half a sent" in response.text and "#STEM" in response.text
    assert "<html" not in response.text  # only the message, to put into the open page
    assert stored(web_app, item_id).content_hash == before


def test_viewer_cannot_approve(client, web_app):
    login(client, "vic@example.org")
    item_id = add_item(web_app, when=T0 + timedelta(hours=1))
    page = client.get(f"/items/{item_id}")
    assert f"/items/{item_id}/approve" not in page.text
    assert "This LinkedIn post needs an OK" in page.text and "your OK" not in client.get("/").text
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
    assert page.status_code == 200 and "Say OK to this message?" in page.text
    with web_app.db.session() as session:
        assert get_item(session, item_id).status == ItemStatus.PENDING_APPROVAL.value  # GET changed nothing
    response = client.post(path)
    assert response.status_code == 200 and "it has your OK" in response.text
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
        data={"body": "Try it: https://example.org/signup", "csrf": csrf_of(page.text)},
    )
    with web_app.db.session() as session:
        row = get_item(session, item_id)
    assert row.status == ItemStatus.PENDING_APPROVAL.value
    assert "utm_source=linkedin" in row.content["body"]


def test_editing_an_email_keeps_every_part_of_it(client, web_app):
    login(client)
    bowl = Asset(id="bowl", url="https://example.org/bowl.png", alt="A bowl")
    web_app.kb.assets.append(bowl)
    email = Content(
        subject="Hello",
        body="Try it: https://example.org/signup",
        sign_off="Warm regards\nThe team",
        footer_note="You get this email because you asked for our news.",
        media=[bowl.media("en")],
    )
    item_id = add_item(
        web_app,
        kind=ActionKind.EMAIL_CAMPAIGN,
        channel="newsletter",
        audience="customers",
        when=T0 + timedelta(days=1),
        content=email,
    )
    page = client.get(f"/items/{item_id}?edit=1").text
    assert "Closing words, below the button" in page and 'asked for our news."' in page
    assert re.search(r'type="radio" name="asset_ids" value="bowl" checked', page)
    form = {"subject": "Hello again", "body": email.body, "sign_off": "Warm regards\r\nThe team"}
    form |= {"footer_note": email.footer_note or "", "asset_ids": "bowl", "csrf": csrf_of(page)}
    client.post(f"/items/{item_id}/edit", data=form)
    with web_app.db.session() as session:
        saved = Content.model_validate(get_item(session, item_id).content)
    assert saved.subject == "Hello again" and saved.media == email.media
    assert (saved.sign_off, saved.footer_note) == (email.sign_off, email.footer_note)
    client.post(f"/items/{item_id}/edit", data=form | {"asset_ids": ""})
    with web_app.db.session() as session:
        assert get_item(session, item_id).content["media"] == []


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
    rooms = {
        "/": "Today",
        "/plan": "Plan",
        "/results": "Results",
        "/results?days=28": "Results",
        "/team": "Team",
        "/log": "Team",
        "/places": "Plan",
        "/places?status=all": "Plan",
    }
    for path, room in rooms.items():
        page = client.get(path)
        assert page.status_code == 200, path
        assert re.search(rf'aria-current="page">{room}\b', page.text), path


def test_the_plan_page_says_where_the_year_stands(client, web_app):
    login(client)
    page = client.get("/plan").text
    assert "always-on, until 31 December" in page and "3 posts and 1 email a week" in page
    web_app.season.phases[0].end = date(2027, 2, 1)
    page = client.get("/plan").text
    assert "The plan ended on 1 February 2027" in page
    web_app.season.phases.clear()
    assert "There is no year plan yet" in client.get("/plan").text


def test_the_team_page_tells_whether_the_timetable_runs(web_app):
    on = TestClient(create_app(web_app), follow_redirects=False)
    login(on)
    page = on.get("/team").text
    assert "Your team works on its own" in page and "Works every 15 minutes" in page
    off = TestClient(create_app(web_app, on_timer=False), follow_redirects=False)
    login(off)
    page = off.get("/team").text
    assert "Your team works when you ask" in page and "Works every" not in page
    assert "trial run: saved to a file, nobody gets it" in page
    assert "/jobs/plan/run" not in page  # only an admin may start a job


def test_open_pages_learn_that_something_changed(client, web_app):
    assert client.get("/pulse").status_code == 303  # not for people who are not signed in
    login(client)
    first = client.get("/pulse").json()
    assert first["working"] == [] and first == client.get("/pulse").json()
    assert f'data-stamp="{first["stamp"]}"' in client.get("/").text
    add_item(web_app, when=T0 + timedelta(hours=1))
    assert client.get("/pulse").json()["stamp"] != first["stamp"]


def test_an_admin_can_put_the_team_to_work(app):
    client = TestClient(create_app(app), base_url="http://localhost", follow_redirects=False)
    page = client.get("/").text
    assert "Nothing is planned yet" in page
    assert client.post("/work", data={"csrf": csrf_of(page)}).headers["location"] == "/"
    for _ in range(100):  # the jobs run in a thread of their own
        with app.db.session() as session:
            runs = [(r.job, r.status) for r in session.scalars(select(JobRunRow).order_by(JobRunRow.id))]
        if runs == [("plan", "ok"), ("prepare", "ok")]:
            break
        time.sleep(0.05)
    assert runs == [("plan", "ok"), ("prepare", "ok")]
    assert "3 messages need your OK" in client.get("/").text


def test_only_an_admin_can_put_the_team_to_work(client):
    login(client)
    assert client.post("/work", data={"csrf": csrf_of(client.get("/").text)}).status_code == 403


def test_errors_are_pages_in_a_browser_and_json_elsewhere(client):
    login(client)
    browser = {"accept": "text/html,application/xhtml+xml"}
    for path in ("/nothing-here", "/items/nope", "/reports/nope"):
        page = client.get(path, headers=browser)
        assert page.status_code == 404 and "There is no such page" in page.text
    expired = client.post("/pause", data={"csrf": "old"}, headers=browser)
    assert expired.status_code == 400
    assert "This page was open too long; reload it and try again. Nothing was changed." in expired.text
    assert client.get("/nothing-here", headers={"accept": "application/json"}).json() == {
        "detail": "Not Found"
    }


def test_the_dashboard_works_below_a_path(web_app):
    client = TestClient(create_app(web_app), root_path="/marketing", follow_redirects=False)
    assert client.get("/").headers["location"].startswith("/marketing/login?next=/")
    page = client.get("/login").text
    assert 'action="/marketing/login"' in page and 'href="/marketing/static/style.css' in page
    data = {"email": "ana@example.org", "password": PASSWORD, "csrf": csrf_of(page), "next": "/plan"}
    assert client.post("/login", data=data).headers["location"] == "/marketing/plan"
    page = client.get("/").text
    assert not re.findall(r'(?:href|action|src)="/(?!marketing/)', page)


def test_two_projects_open_side_by_side_keep_their_sign_ins(make_app):
    names = set()
    for project in ("One", "Two"):
        app = make_app({"project": {"name": project}})
        page = TestClient(create_app(app), base_url="http://localhost").get("/login")
        names.update(page.cookies.keys())
    assert len(names) == 2


def test_unsubscribe(client, web_app):
    with web_app.db.session() as session:
        session.add(
            ContactRow(
                email="t@x.org",
                audience="customers",
                language="de",
                consent_at=datetime(2027, 1, 1, tzinfo=UTC),
                unsubscribe_token="tok123",
            )
        )
    login(client)
    page = client.get("/unsubscribe/tok123").text
    assert "Keine E-Mails mehr?" in page and '<html lang="de">' in page  # the reader's language
    assert "<nav" not in page  # nothing of the dashboard, even for someone who is signed in to it
    assert "No more emails?" in client.get("/unsubscribe/unknown").text  # says nothing about the token
    assert "Sie sind abgemeldet" in client.post("/unsubscribe/tok123").text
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
    assert response.status_code == 200 and response.json()["text"] == "Ana said OK."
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
