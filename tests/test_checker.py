from __future__ import annotations

import json
from datetime import date

from marketing_agent.agents.checker import Checker, extract_dates
from marketing_agent.models import ActionKind, Content, MediaRef, Severity
from marketing_agent.repository import get_item
from tests.conftest import add_item

REF = date(2027, 3, 2)
ISSUE = json.dumps(
    {"issues": [{"code": "unsupported_claim", "severity": "error", "message": "prize not in facts"}]}
)


def codes(report) -> set[str]:
    return {i.code for i in report.issues}


def check(app, content: Content, **kw):
    item_id = add_item(app, content=content, **kw)
    with app.db.session() as session:
        item = get_item(session, item_id)
    return Checker(app).check(item, content, use_llm=False, verify_links=False)


def test_extract_dates_many_formats():
    text = (
        "Start 2027-12-01, Frist 24.12.2027, kurz 3.12., am 1. Dezember, on December 5th, 2027, "
        "on 6 December, em 7 de dezembro de 2027. Version 1.5 and 10.30 Uhr are not dates."
    )
    found = {d for _, d in extract_dates(text, REF)}
    assert found == {date(2027, 12, d) for d in (1, 24, 3, 5, 6, 7)} | {date(2027, 12, 1)}


def test_year_inferred_near_reference():
    assert extract_dates("am 2. Januar", date(2027, 12, 20))[0][1] == date(2028, 1, 2)


def test_clean_post_passes(app):
    report = check(app, Content(body="Register your class: https://example.org/register?utm_source=x"))
    assert report.passed, report.issues


def test_unknown_link_is_an_error(app):
    report = check(app, Content(body="See https://evil.example.com/page"))
    assert "unknown_link" in codes(report)
    assert not report.passed


def test_placeholder_is_an_error(app):
    assert "placeholder" in codes(check(app, Content(body="Join us on [insert date] TODO")))


def test_unknown_date_is_an_error(app):
    report = check(app, Content(body="Registration closes on 15 March 2027."))
    assert "unknown_date" in codes(report)
    known = check(app, Content(body="Registration opened on 1 November 2026."))
    assert "unknown_date" not in codes(known)


def test_publish_date_is_allowed(app):
    assert "unknown_date" not in codes(check(app, Content(body="Today, 2 March, we start.")))


def test_too_long_for_channel(app):
    report = check(app, Content(body="x" * 301), channel="bluesky")
    assert "too_long" in codes(report)


def test_personal_email_in_social_post(app):
    report = check(app, Content(body="Write to jane.doe@gmail.com or hello@example.org"))
    messages = [i.message for i in report.issues if i.code == "personal_data"]
    assert len(messages) == 1 and "jane.doe" in messages[0]


def test_banned_phrase_warning(app):
    report = check(app, Content(body="This game-changer will unlock the power of science"))
    banned = [i for i in report.issues if i.code == "banned_phrase"]
    assert banned and all(i.severity == Severity.WARNING for i in banned)


def test_email_needs_subject_and_footer_facts(make_app):
    app = make_app()
    report = check(
        app, Content(body="Hello"), kind=ActionKind.EMAIL_CAMPAIGN, channel="newsletter", audience="teachers"
    )
    assert "subject_missing" in codes(report)
    app.kb.facts.organization.imprint_url = None
    report = check(
        app,
        Content(subject="Hi", body="Hello"),
        kind=ActionKind.EMAIL_CAMPAIGN,
        channel="newsletter",
        audience="teachers",
    )
    assert "footer_facts" in codes(report)


def test_media_rules(app):
    report = check(
        app, Content(body="Look", media=[MediaRef(url="http://example.org/a.png", asset_id="nope")])
    )
    assert {"unknown_asset", "media_url", "alt_text"} <= codes(report)


def test_llm_review_issues_are_added(make_app):
    app = make_app(
        {
            "llm": {
                "providers": {
                    "offline": {
                        "type": "fake",
                        "options": {"responses": {"checker": [ISSUE]}},
                    }
                }
            }
        }
    )
    item_id = add_item(app)
    with app.db.session() as session:
        item = get_item(session, item_id)
    report = Checker(app).check(item, Content(body="Win a laptop! https://example.org/"), verify_links=False)
    assert "unsupported_claim" in codes(report)
    assert not report.passed


def test_link_verification(app, respx_mock):
    respx_mock.head("https://example.org/gone").respond(404)
    respx_mock.head("https://example.org/ok").respond(200)
    item_id = add_item(app)
    with app.db.session() as session:
        item = get_item(session, item_id)
    report = Checker(app).check(
        item,
        Content(body="https://example.org/gone https://example.org/ok"),
        use_llm=False,
        verify_links=True,
    )
    broken = [i for i in report.issues if i.code == "broken_link"]
    assert len(broken) == 1 and "gone" in broken[0].message
