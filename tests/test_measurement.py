from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from marketing_agent.agents import planner as planner_module
from marketing_agent.agents.analyst import Analyst
from marketing_agent.agents.writer import Writer
from marketing_agent.channels.email.console import ConsoleEmailChannel
from marketing_agent.db import ContactRow, DeliveryRow, ItemRow, SignalRow
from marketing_agent.errors import AdapterError, TransientAdapterError
from marketing_agent.measurement import STATS_SOURCE, Results, markdown, results, tags_for
from marketing_agent.models import ActionKind, Brief, Content, EmailStats, ItemStatus, SignalPoint
from marketing_agent.pipeline import Pipeline
from marketing_agent.rendering import page_markdown_to_html
from marketing_agent.repository import set_content
from marketing_agent.scheduler import build_scheduler
from marketing_agent.signals import upsert_points
from marketing_agent.utm import find_urls

SENT = datetime(2027, 2, 24, 8, 30, tzinfo=UTC)  # Wednesday 24 Feb, 09:30 in Berlin


def published(
    app,
    *,
    kind: ActionKind = ActionKind.EMAIL_CAMPAIGN,
    channel: str = "newsletter",
    audience: str | None = "customers",
    ref: str | None = None,
    when: datetime = SENT,
    external_id: str | None = "campaign-1",
    intent: str = "Spring update",
    status: ItemStatus = ItemStatus.PUBLISHED,
) -> str:
    with app.db.session() as session:
        item = ItemRow(
            kind=kind.value,
            channel=channel,
            audience=audience,
            language="en",
            status=status.value,
            autonomy="one_tap",
            brief=Brief(intent=intent, ref=ref).model_dump(mode="json"),
            scheduled_for=when,
            published_at=when,
            external_id=external_id,
            campaign="quickstart",
        )
        set_content(item, Content(subject=intent, body="Try it: https://example.org/signup"))
        session.add(item)
        session.flush()
        return item.id


def counted(app, day: date, value: float, **dims: str) -> None:
    with app.db.session() as session:
        upsert_points(session, "platform", [SignalPoint("signups", day, value, dims)])


@pytest.fixture
def stats(monkeypatch):
    """Make the console email channel report the given numbers per campaign id."""
    numbers: dict[str, EmailStats | Exception] = {}

    def campaign_stats(self, external_id: str, *, item_id: str, sent_at: datetime) -> EmailStats | None:
        value = numbers.get(external_id)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(ConsoleEmailChannel, "campaign_stats", campaign_stats)
    return numbers


def stat_rows(app) -> dict[str, float]:
    with app.db.session() as session:
        rows = session.scalars(select(SignalRow).where(SignalRow.source == STATS_SOURCE))
        return {r.metric: r.value for r in rows}


# ---------------------------------------------------------------------------------------------- tags


def test_report_reads_the_tags_the_writer_set(app):
    item_id = published(app, kind=ActionKind.SOCIAL_POST, channel="linkedin", audience=None, ref="Door 1!")
    with app.db.session() as session:
        item = session.get(ItemRow, item_id)
        body = Writer(app).tag(item, Content(body="Try it: https://example.org/signup")).body
        tags = tags_for(app.cfg, item, app.season.campaign)
    (url,) = find_urls(body)
    assert f"utm_source={tags.source}" in url
    assert f"utm_medium={tags.medium}" in url
    assert f"utm_campaign={tags.campaign}" in url
    assert f"utm_content={tags.content}" in url
    assert (tags.source, tags.medium, tags.content) == ("linkedin", "social", "door-1")


# ----------------------------------------------------------------------------------------- import


def test_email_statistics_are_imported_and_refreshed(app, stats):
    item_id = published(app)
    stats["campaign-1"] = EmailStats(sent=120, delivered=118, opens=40, clicks=9, unsubscribes=1)
    run = Pipeline(app).publisher.collect_stats()
    assert run.updated == [item_id]
    assert stat_rows(app) == {
        "email_sent": 120,
        "email_delivered": 118,
        "email_opens": 40,
        "email_clicks": 9,
        "email_unsubscribes": 1,
    }
    with app.db.session() as session:
        row = session.scalars(select(SignalRow).where(SignalRow.metric == "email_clicks")).one()
        assert row.day == date(2027, 2, 24)  # the local day it was sent
        assert row.dims == {
            "item": item_id,
            "channel": "newsletter",
            "audience": "customers",
            "campaign": "quickstart",
            "utm_content": item_id[:8],
        }

    stats["campaign-1"] = EmailStats(sent=120, delivered=118, opens=55, clicks=12, unsubscribes=1)
    Pipeline(app).publisher.collect_stats()
    assert stat_rows(app)["email_clicks"] == 12  # updated in place, not added up
    with app.db.session() as session:
        assert len(list(session.scalars(select(SignalRow).where(SignalRow.source == STATS_SOURCE)))) == 5


def test_only_recent_sent_emails_are_asked(app, stats):
    published(app, when=app.clock.now() - timedelta(days=31), external_id="old")
    published(app, external_id=None)  # never reached the provider
    published(app, kind=ActionKind.SOCIAL_POST, channel="linkedin", audience=None, external_id="post")
    stats["old"] = EmailStats(sent=1)
    run = Pipeline(app).publisher.collect_stats()
    assert run.updated == run.failed == run.not_reported == []


def test_a_channel_without_statistics_is_reported_as_such(app):
    item_id = published(app)
    run = Pipeline(app).publisher.collect_stats()
    assert run.not_reported == [item_id]
    assert stat_rows(app) == {}


def test_a_failing_campaign_does_not_stop_the_others_but_fails_the_job(app, stats):
    published(app, external_id="broken")
    good = published(app, external_id="fine", when=SENT + timedelta(hours=1))
    stats["broken"] = TransientAdapterError("brevo: HTTP 503")
    stats["fine"] = EmailStats(sent=10)
    with pytest.raises(AdapterError, match=r"email statistics of item .* brevo: HTTP 503"):
        Pipeline(app).pull_signals()
    assert stat_rows(app) == {"email_sent": 10}
    with app.db.session() as session:
        row = session.scalars(select(SignalRow).where(SignalRow.source == STATS_SOURCE)).one()
        assert row.dims["item"] == good


def test_a_failing_source_does_not_stop_the_others(make_app, stats):
    broken = {"path": "./missing.csv", "metric": "x", "date_field": "d", "value_field": "v"}
    app = make_app({"signals": {"sources": {"broken": {"type": "csv", "settings": broken}}}})
    app.clock.set(datetime(2026, 12, 10, 9, tzinfo=UTC))
    published(app, when=datetime(2026, 12, 3, 8, tzinfo=UTC))
    stats["campaign-1"] = EmailStats(sent=5)
    with pytest.raises(AdapterError, match=r"broken: signals source broken: .*missing\.csv not found"):
        Pipeline(app).pull_signals()
    with app.db.session() as session:
        sources = set(session.scalars(select(SignalRow.source)))
    assert sources == {"signups", STATS_SOURCE}  # the CSV and the email statistics still went in


def test_signals_job_runs_for_email_statistics_without_sources(make_app):
    app = make_app({"signals": {"sources": {"signups": {"enabled": False}}}})
    assert app.cfg.imports_signals()
    assert Pipeline(app).cycle()["signals"] == {}
    assert build_scheduler(Pipeline(app)).get_job("signals") is not None

    social = {name: conf for name, conf in app.cfg.channels.items() if conf.kind == "social"}
    assert not app.cfg.model_copy(update={"channels": social}).imports_signals()


def test_smtp_reports_what_its_delivery_log_knows(make_app):
    app = make_app(
        {
            "channels": {
                "newsletter": {
                    "type": "smtp",
                    "settings": {
                        "host": "localhost",
                        "sender_email": "news@example.org",
                        "sender_name": "News",
                    },
                }
            }
        }
    )
    item_id = published(app)
    with app.db.session() as session:
        contacts = [
            ContactRow(email=f"t{i}@example.org", audience="customers", consent_at=SENT) for i in range(3)
        ]
        session.add_all(contacts)
        session.flush()
        session.add_all(DeliveryRow(item_id=item_id, contact_id=c.id, sent_at=SENT) for c in contacts)
    channel = app.email_channel("newsletter")
    assert channel.campaign_stats("smtp-1", item_id=item_id, sent_at=SENT) == EmailStats(sent=3)


# ------------------------------------------------------------------------------------- attribution


def test_signups_are_attributed_to_channels_and_items(app):
    email = published(app, ref="spring-update")
    post = published(
        app, kind=ActionKind.SOCIAL_POST, channel="linkedin", audience=None, ref="door-1", intent="Door 1"
    )
    day = date(2027, 2, 25)
    counted(app, day, 5, utm_source="newsletter", utm_campaign="quickstart", utm_content="spring-update")
    counted(app, day, 3, utm_source="linkedin", utm_content="door-1")  # campaign not recorded: still unique
    counted(app, day, 2, utm_source="linkedin")  # the product kept the source only
    counted(app, day, 4)  # no tags at all
    counted(app, day, 1, utm_source="linkedin", utm_content="from-last-year")
    counted(app, date(2027, 2, 18), 6, utm_source="newsletter")  # the period before
    with app.db.session() as session:
        data = results(session, app.cfg, app.tz, "quickstart", start=date(2027, 2, 22), end=date(2027, 2, 28))
    assert data.total == 15
    assert data.previous_total == 6
    assert data.by_channel == {"linkedin": 6, "newsletter": 5}
    assert data.untagged == 4
    assert data.unmatched == 1
    by_item = {tuple(link.items): link.conversions for link in data.links}
    assert by_item == {(email,): 5, (post,): 3}
    (sent,) = data.emails
    assert (sent.item_id, sent.conversions, sent.title) == (email, 5, "Spring update")


def test_what_a_person_sent_themselves_counts_like_the_rest(app):
    post = published(
        app,
        kind=ActionKind.SOCIAL_POST,
        channel="linkedin",
        audience=None,
        ref="door-1",
        intent="Door 1",
        status=ItemStatus.HANDED_OFF,
    )
    counted(app, date(2027, 2, 25), 3, utm_source="linkedin", utm_content="door-1")
    with app.db.session() as session:
        data = results(session, app.cfg, app.tz, "quickstart", start=date(2027, 2, 22), end=date(2027, 2, 28))
    assert [(link.items, link.conversions) for link in data.links] == [([post], 3)] and not data.unmatched
    assert Analyst(app).run(end=date(2027, 2, 28)).data["context"]["published"] == {"linkedin": 1}


def test_the_same_tags_on_two_campaigns_are_not_guessed(app):
    published(app, kind=ActionKind.SOCIAL_POST, channel="linkedin", audience=None, ref="door-1")
    with app.db.session() as session:
        item = session.scalars(select(ItemRow)).one()
        other = ItemRow(
            kind=item.kind,
            channel=item.channel,
            language="en",
            status=ItemStatus.PUBLISHED.value,
            autonomy="one_tap",
            brief=dict(item.brief),
            scheduled_for=SENT,
            published_at=SENT,
            campaign="other-campaign",
        )
        session.add(other)
    counted(app, date(2027, 2, 25), 2, utm_source="linkedin", utm_content="door-1")
    counted(
        app, date(2027, 2, 25), 1, utm_source="linkedin", utm_content="door-1", utm_campaign="other-campaign"
    )
    with app.db.session() as session:
        data = results(session, app.cfg, app.tz, "quickstart", start=date(2027, 2, 22), end=date(2027, 2, 28))
    assert data.unmatched == 2  # without a campaign tag the two items cannot be told apart
    assert sorted(link.conversions for link in data.links) == [0, 1]


def test_email_rates_use_delivered_messages(app, stats):
    published(app)
    stats["campaign-1"] = EmailStats(sent=200, delivered=160, opens=40, clicks=8, bounces=40)
    Pipeline(app).publisher.collect_stats()
    with app.db.session() as session:
        (email,) = results(
            session, app.cfg, app.tz, "quickstart", start=date(2027, 2, 22), end=date(2027, 2, 28)
        ).emails
    assert (email.open_rate, email.click_rate) == (25.0, 5.0)


# ----------------------------------------------------------------------------------------- report


def test_weekly_report_shows_results(app, stats):
    published(app, ref="spring-update")
    stats["campaign-1"] = EmailStats(sent=120, delivered=118, opens=40, clicks=9, unsubscribes=1, bounces=2)
    Pipeline(app).publisher.collect_stats()
    counted(app, date(2027, 2, 25), 5, utm_source="newsletter", utm_content="spring-update")
    counted(app, date(2027, 2, 26), 2)
    report = Analyst(app).run()
    body = report.body_markdown
    assert "## Sign-ups by channel" in body
    assert "| newsletter | 5 |" in body
    assert "Without a source tag: 2." in body
    assert "| newsletter | Spring update | 5 |" in body
    assert "## Email campaigns" in body
    assert "| Spring update | 120 | 118 | 40 (33.9%) | 9 (7.6%) | 1 | 2 | 5 |" in body
    assert "email_opens" not in body  # the email numbers appear in their own table only
    context = report.data["context"]
    assert context["results"]["conversions_by_channel"] == {"newsletter": 5}
    assert "email_sent" not in context["signals"]


def test_report_without_measurements_has_no_empty_sections(app):
    body = Analyst(app).run().body_markdown
    assert "## Sign-ups by channel" not in body
    assert "## Email campaigns" not in body


def test_planner_sees_the_results(app, monkeypatch):
    published(app, ref="spring-update")
    counted(app, date(2027, 2, 25), 5, utm_source="newsletter", utm_content="spring-update")
    seen: list[str] = []
    original = planner_module.complete_json

    def spy(provider, *, user, **kwargs):
        seen.append(user)
        return original(provider, user=user, **kwargs)

    monkeypatch.setattr(planner_module, "complete_json", spy)
    Pipeline(app).planner.run()
    (context,) = seen
    assert '"results_last_28_days"' in context
    assert '"conversions_by_channel": {\n      "newsletter": 5.0' in context


def test_table_cells_are_escaped(app):
    data = Results("signups", total=3, has_conversions=True, by_channel={"news|letter": 3})
    text = "\n".join(markdown(data))
    assert "| news\\|letter | 3 |" in text
    assert "<td>news|letter</td>" in page_markdown_to_html(text)
