from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from marketing_agent.channels.base import build_channel
from marketing_agent.channels.email.smtp import SMTPChannel
from marketing_agent.config import AudienceConfig
from marketing_agent.db import ContactRow
from marketing_agent.errors import PermanentAdapterError, TransientAdapterError
from marketing_agent.rendering import RenderedEmail

EMAIL = RenderedEmail(
    subject="Hello", preheader="Pre", html="<p>Hi UNSUB</p>", text="Hi UNSUB", language="de"
)
AUD = AudienceConfig(list_id="123", description="teachers")


def channel(app, type_: str, settings: dict, audiences: dict | None = None):
    app.cfg.channels["mail"] = app.cfg.channels["newsletter"].model_copy(
        update={"type": type_, "settings": settings, "audiences": audiences or {"teachers": AUD}}
    )
    return build_channel(app.cfg, "mail", app.adapter_ctx)


def test_mailjet_campaign_flow(app, respx_mock):
    create = respx_mock.post("https://api.mailjet.com/v3/REST/campaigndraft").respond(
        json={"Data": [{"ID": 42}]}
    )
    content = respx_mock.post("https://api.mailjet.com/v3/REST/campaigndraft/42/detailcontent").respond(
        json={}
    )
    send = respx_mock.post("https://api.mailjet.com/v3/REST/campaigndraft/42/send").respond(
        json={"Data": [{}]}
    )
    ch = channel(
        app, "mailjet", {"api_key": "k", "api_secret": "s", "sender_name": "Team", "sender_email": "a@b.de"}
    )
    assert ch.unsubscribe_placeholder("de") == "[[UNSUB_LINK_DE]]"
    assert ch.unsubscribe_placeholder("pt") == "[[UNSUB_LINK_EN]]"
    result = ch.send_campaign(EMAIL, audience_key="teachers", audience=AUD, item_id="abcdef123")
    assert result.external_id == "42"
    body = json.loads(create.calls[0].request.content)
    assert body["ContactsListID"] == 123 and body["Locale"] == "de_DE" and body["SenderEmail"] == "a@b.de"
    assert json.loads(content.calls[0].request.content) == {"Html-part": EMAIL.html, "Text-part": EMAIL.text}
    assert send.called
    assert create.calls[0].request.headers["authorization"].startswith("Basic ")


def test_mailjet_send_is_not_retried(app, respx_mock, monkeypatch):
    monkeypatch.setattr("marketing_agent.http.time.sleep", lambda s: None)
    respx_mock.post("https://api.mailjet.com/v3/REST/campaigndraft").respond(json={"Data": [{"ID": 1}]})
    respx_mock.post("https://api.mailjet.com/v3/REST/campaigndraft/1/detailcontent").respond(json={})
    send = respx_mock.post("https://api.mailjet.com/v3/REST/campaigndraft/1/send").respond(503)
    ch = channel(
        app, "mailjet", {"api_key": "k", "api_secret": "s", "sender_name": "T", "sender_email": "a@b.de"}
    )
    with pytest.raises(TransientAdapterError):
        ch.send_campaign(EMAIL, audience_key="teachers", audience=AUD, item_id="x")
    assert send.call_count == 1


def test_mailjet_needs_list(app):
    ch = channel(
        app, "mailjet", {"api_key": "k", "api_secret": "s", "sender_name": "T", "sender_email": "a@b.de"}
    )
    with pytest.raises(PermanentAdapterError, match="list_id"):
        ch.send_campaign(EMAIL, audience_key="t", audience=AudienceConfig(), item_id="x")


def test_sendgrid_single_send(app, respx_mock):
    create = respx_mock.post("https://api.sendgrid.com/v3/marketing/singlesends").respond(json={"id": "ss1"})
    schedule = respx_mock.put("https://api.sendgrid.com/v3/marketing/singlesends/ss1/schedule").respond(
        json={}
    )
    ch = channel(
        app,
        "sendgrid",
        {
            "api_key": "SG.x",
            "sender_id": 7,
            "suppression_group_id": 9,
            "sender_name": "T",
            "sender_email": "a@b.de",
        },
    )
    assert ch.send_campaign(EMAIL, audience_key="teachers", audience=AUD, item_id="x").external_id == "ss1"
    body = json.loads(create.calls[0].request.content)
    assert body["send_to"] == {"list_ids": ["123"]}
    assert body["email_config"]["suppression_group_id"] == 9 and body["email_config"]["sender_id"] == 7
    assert json.loads(schedule.calls[0].request.content) == {"send_at": "now"}
    assert create.calls[0].request.headers["authorization"] == "Bearer SG.x"


def test_sendgrid_requires_unsubscribe_setting(app):
    from marketing_agent.errors import ConfigError

    with pytest.raises(ConfigError, match="suppression_group_id"):
        channel(
            app, "sendgrid", {"api_key": "x", "sender_id": 1, "sender_name": "T", "sender_email": "a@b.de"}
        )


def test_brevo_campaign(app, respx_mock):
    create = respx_mock.post("https://api.brevo.com/v3/emailCampaigns").respond(201, json={"id": 5})
    send = respx_mock.post("https://api.brevo.com/v3/emailCampaigns/5/sendNow").respond(204)
    ch = channel(app, "brevo", {"api_key": "xkeysib", "sender_name": "T", "sender_email": "a@b.de"})
    assert ch.unsubscribe_placeholder("de") == "{{ unsubscribe }}"
    assert ch.send_campaign(EMAIL, audience_key="teachers", audience=AUD, item_id="x").external_id == "5"
    body = json.loads(create.calls[0].request.content)
    assert body["recipients"] == {"listIds": [123]} and body["previewText"] == "Pre"
    assert create.calls[0].request.headers["api-key"] == "xkeysib"
    assert send.called


def test_mailchimp_campaign_and_test(app, respx_mock):
    base = "https://us21.api.mailchimp.com/3.0"
    create = respx_mock.post(f"{base}/campaigns").respond(json={"id": "c1"})
    content = respx_mock.put(f"{base}/campaigns/c1/content").respond(json={})
    send = respx_mock.post(f"{base}/campaigns/c1/actions/send").respond(204)
    test = respx_mock.post(f"{base}/campaigns/c1/actions/test").respond(204)
    delete = respx_mock.delete(f"{base}/campaigns/c1").respond(204)
    ch = channel(app, "mailchimp", {"api_key": "abc-us21", "sender_name": "T", "sender_email": "a@b.de"})
    assert ch.unsubscribe_placeholder("en") == "*|UNSUB|*"
    ch.send_campaign(EMAIL, audience_key="teachers", audience=AUD, item_id="x")
    assert json.loads(create.calls[0].request.content)["recipients"] == {"list_id": "123"}
    assert json.loads(content.calls[0].request.content)["plain_text"] == "Hi UNSUB"
    assert send.called
    ch.send_test(EMAIL, ["me@b.de"])
    assert json.loads(test.calls[0].request.content) == {"test_emails": ["me@b.de"], "send_type": "html"}
    assert delete.called


class FakeSMTP:
    sent: list = []

    def __init__(self, host, port, timeout=None):
        self.host = host

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        if msg["To"] == "fail@x.org":
            raise OSError("connection dropped")
        FakeSMTP.sent.append(msg)

    def noop(self):
        pass

    def quit(self):
        pass


def test_smtp_sends_only_to_consenting_contacts_and_resumes(app, monkeypatch):
    FakeSMTP.sent = []
    monkeypatch.setattr("marketing_agent.channels.email.smtp.smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr("marketing_agent.channels.email.smtp.time.sleep", lambda s: None)
    with app.db.session() as session:
        app.db.create_all()
        now = datetime(2027, 1, 1, tzinfo=UTC)
        session.add_all(
            [
                ContactRow(email="a@x.org", audience="teachers", consent_at=now, consent_source="form"),
                ContactRow(email="fail@x.org", audience="teachers", consent_at=now, consent_source="form"),
                ContactRow(email="noconsent@x.org", audience="teachers"),
                ContactRow(email="gone@x.org", audience="teachers", consent_at=now, unsubscribed_at=now),
                ContactRow(email="other@x.org", audience="parents", consent_at=now),
            ]
        )
    from tests.conftest import add_item

    item_id = add_item(app)
    ch = channel(
        app, "smtp", {"host": "smtp.example.org", "sender_name": "T", "sender_email": "a@example.org"}
    )
    assert isinstance(ch, SMTPChannel)
    email = RenderedEmail(
        subject="S",
        preheader="",
        html="<a href='{{unsubscribe_url}}'>u</a>",
        text="u: {{unsubscribe_url}}",
        language="en",
    )
    with pytest.raises(TransientAdapterError, match="after 1 message"):
        ch.send_campaign(email, audience_key="teachers", audience=AUD, item_id=item_id)
    assert [m["To"] for m in FakeSMTP.sent] == ["a@x.org"]
    msg = FakeSMTP.sent[0]
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "/unsubscribe/" in msg["List-Unsubscribe"]
    assert "{{unsubscribe_url}}" not in msg.get_body(("plain",)).get_content()
    # the failing address recovers; a retry must not mail a@x.org again
    with app.db.session() as session:
        session.query(ContactRow).filter_by(email="fail@x.org").update({"email": "b@x.org"})
    result = ch.send_campaign(email, audience_key="teachers", audience=AUD, item_id=item_id)
    assert [m["To"] for m in FakeSMTP.sent] == ["a@x.org", "b@x.org"]
    assert result.details == {"sent": 1, "previously_sent": 1}


def test_smtp_refuses_empty_audience(app, monkeypatch):
    monkeypatch.setattr("marketing_agent.channels.email.smtp.smtplib.SMTP", FakeSMTP)
    ch = channel(app, "smtp", {"host": "h", "sender_name": "T", "sender_email": "a@example.org"})
    with pytest.raises(PermanentAdapterError, match="no contacts with recorded consent"):
        ch.send_campaign(EMAIL, audience_key="nobody", audience=AUD, item_id="x")


def test_http_errors_are_classified(app, respx_mock, monkeypatch):
    monkeypatch.setattr("marketing_agent.http.time.sleep", lambda s: None)
    route = respx_mock.post("https://api.brevo.com/v3/emailCampaigns")
    route.side_effect = [
        httpx.Response(429, headers={"retry-after": "0"}),
        httpx.Response(400, json={"code": "bad"}),
    ]
    ch = channel(app, "brevo", {"api_key": "k", "sender_name": "T", "sender_email": "a@b.de"})
    with pytest.raises(PermanentAdapterError, match="HTTP 400"):
        ch.send_campaign(EMAIL, audience_key="teachers", audience=AUD, item_id="x")
    assert route.call_count == 2
