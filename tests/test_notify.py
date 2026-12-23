"""What people read in their chat or mailbox when a message needs them."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from marketing_agent.approvals import ApprovalLinks
from marketing_agent.models import Content, ItemStatus
from marketing_agent.notify import build_notifiers, headline, remarks
from marketing_agent.repository import get_item
from tests.conftest import T0, add_item

LINKS = ApprovalLinks("https://d.example/items/1", "https://d.example/yes", "https://d.example/no")
HOOK = "https://chat.example/hook"


def summary(app, status: ItemStatus = ItemStatus.PENDING_APPROVAL, *issues: tuple[str, str], **row):
    item_id = add_item(
        app, status=status, when=T0 + timedelta(days=1), content=Content(body="Write invoices")
    )
    with app.db.session() as session:
        item = get_item(session, item_id)
        item.brief = {**item.brief, "reason": "Nobody posted about it this month."}
        item.check_report = {
            "issues": [{"code": "x", "severity": "error", "source": s, "message": m} for s, m in issues]
        }
        for name, value in row.items():
            setattr(item, name, value)
        return app.summary(item)


@pytest.mark.parametrize(
    ("event", "said"),
    [
        ("pending_approval", "LinkedIn post in English needs an OK (Wed 3 Mar 2027, 10:00)"),
        ("needs_attention", "LinkedIn post in English needs help (Wed 3 Mar 2027, 10:00)"),
        ("published", "LinkedIn post in English is out (Wed 3 Mar 2027, 10:00)"),
        ("failed", "LinkedIn post in English did not go out (Wed 3 Mar 2027, 10:00)"),
        (
            "vetoable",
            "LinkedIn post in English goes out by itself unless someone stops it (Wed 3 Mar 2027, 10:00)",
        ),
    ],
)
def test_the_first_line_says_what_it_is_and_what_it_needs(app, event: str, said: str):
    assert headline(event, summary(app)) == said


def test_a_post_that_only_lacks_its_picture_says_so(app):
    missing = {
        "code": "media_required",
        "severity": "error",
        "message": "It takes no post without a picture.",
    }
    item = summary(app, ItemStatus.NEEDS_ATTENTION, check_report={"issues": [missing]})
    assert headline("needs_attention", item).startswith("LinkedIn post in English needs a picture (")


def test_what_to_know_before_deciding(app):
    why = ("Why", "Nobody posted about it this month.")
    doubt, fault = ("llm", "Is it free?"), ("rules", "It is too long.")
    assert remarks("pending_approval", summary(app)) == [why]
    assert remarks("pending_approval", summary(app, ItemStatus.PENDING_APPROVAL, doubt)) == [
        why,
        ("Look at this first", "Is it free?"),
    ]
    stopped = summary(app, ItemStatus.NEEDS_ATTENTION, fault, error="checks still failing")
    assert remarks("needs_attention", stopped) == [why, ("It cannot go out like this", "It is too long.")]
    failed = summary(app, ItemStatus.FAILED, error="LinkedIn refused the key")
    assert remarks("failed", failed) == [why, ("What went wrong", "LinkedIn refused the key")]
    assert remarks("published", summary(app, ItemStatus.PUBLISHED)) == []


@pytest.mark.parametrize(
    ("type_", "settings"), [("slack", {"webhook_url": HOOK}), ("teams", {"webhook_url": HOOK})]
)
def test_chat_shows_the_message_and_the_way_to_decide(make_app, respx_mock, type_: str, settings: dict):
    route = respx_mock.post(HOOK).respond(200, json={})
    app = make_app(
        {
            "approvals": {
                "notifiers": {"chat": {"type": type_, "settings": settings, "events": ["pending_approval"]}},
                "rota": {"wed": "ana@example.org"},
            }
        }
    )
    (chat,) = [n for n in build_notifiers(app.cfg, app.adapter_ctx) if n.name == "chat"]
    chat.item_event(
        "pending_approval", summary(app, ItemStatus.PENDING_APPROVAL, ("llm", "<!channel>")), LINKS
    )
    sent = json.dumps(json.loads(route.calls[0].request.content), ensure_ascii=False)
    for text in ("needs an OK", "Write invoices", "Look at this first", "ana@example.org", "Say OK…"):
        assert text in sent, text
    assert "one_tap" not in sent and "social_post" not in sent
    assert type_ != "slack" or "<!channel>" not in sent  # a draft cannot call everyone
