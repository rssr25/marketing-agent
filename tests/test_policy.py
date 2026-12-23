from __future__ import annotations

from datetime import UTC, datetime, timedelta

from marketing_agent.config import CapRule
from marketing_agent.models import ActionKind, Autonomy, ItemStatus
from marketing_agent.policy import emails_a_week
from tests.conftest import add_item


def test_autonomy_ceilings(make_app):
    app = make_app(
        {"policy": {"autonomy": {"email_campaign": "auto", "outreach": "auto", "social_post": "auto"}}}
    )
    assert app.policy.autonomy_for(ActionKind.EMAIL_CAMPAIGN, "newsletter") == Autonomy.ONE_TAP
    assert app.policy.autonomy_for(ActionKind.OUTREACH, "outreach") == Autonomy.DRAFT_ONLY
    assert app.policy.autonomy_for(ActionKind.SOCIAL_POST, "linkedin") == Autonomy.AUTO


def test_channel_override(make_app):
    app = make_app({"policy": {"channel_autonomy": {"bluesky": "auto_with_veto"}}})
    assert app.policy.autonomy_for(ActionKind.SOCIAL_POST, "bluesky") == Autonomy.AUTO_WITH_VETO
    assert app.policy.autonomy_for(ActionKind.SOCIAL_POST, "linkedin") == Autonomy.ONE_TAP


def test_whoever_plans_knows_the_rules(make_app):
    rules = {
        "caps": [{"channel": "linkedin", "kind": "social_post", "max_items": 1, "per_days": 2}],
        "audience_cooldown_days": 7,
        "quiet_hours": {"start": "21:00", "end": "07:00"},
        "blocked_weekdays": {"email_campaign": ["sat", "sun"]},
        "blackout_dates": ["2027-03-26"],
    }
    assert make_app({"policy": rules}).policy.in_words() == [
        "at most 1 social_post per 2 day(s) on linkedin",
        "at least 7 days between two emails to the same audience",
        "nothing between 21:00 and 07:00",
        "no email_campaign on sat, sun",
        "nothing on 2027-03-26",
    ]


def test_how_many_emails_a_week_the_caps_leave_room_for():
    monthly = CapRule(channel="news", kind="email_campaign", max_items=1, per_days=28)
    weekly = CapRule(channel="club-*", kind="email_campaign", max_items=2, per_days=7)
    posts = CapRule(channel="*", kind="social_post", max_items=1, per_days=1)
    caps, lists = [monthly, weekly, posts], ["news", "club-north"]
    assert emails_a_week(caps, lists) == 2.25
    assert emails_a_week(caps, lists, ["linkedin", "news"]) == 0.25
    assert emails_a_week(caps, lists, ["linkedin"]) == 0  # this phase writes to no list
    assert emails_a_week([posts], lists) is None and emails_a_week(caps, []) is None
    every_message = CapRule(channel="*", max_items=1, per_days=70)
    assert emails_a_week([*caps, every_message], ["news"]) == 0.1  # the strictest one counts


def test_quiet_hours_move_to_morning(app):
    late = datetime(2027, 3, 2, 21, 30, tzinfo=UTC)  # 22:30 Berlin
    moved = app.policy.next_allowed_time(ActionKind.SOCIAL_POST, late)
    assert moved.astimezone(app.tz).hour == 7
    assert moved.astimezone(app.tz).day == 3


def test_blocked_weekday_for_email(app):
    saturday = datetime(2027, 3, 6, 9, 0, tzinfo=UTC)
    moved = app.policy.next_allowed_time(ActionKind.EMAIL_CAMPAIGN, saturday)
    assert moved.astimezone(app.tz).weekday() == 0  # Monday
    # social posts are not blocked on weekends in the quickstart
    assert app.policy.next_allowed_time(ActionKind.SOCIAL_POST, saturday) == saturday


def test_blackout_dates(make_app):
    app = make_app({"policy": {"blackout_dates": ["2027-03-02"]}})
    moved = app.policy.next_allowed_time(ActionKind.SOCIAL_POST, datetime(2027, 3, 2, 9, 0, tzinfo=UTC))
    assert moved.astimezone(app.tz).date().isoformat() == "2027-03-03"


def test_social_cap_per_day(app):
    add_item(app, status=ItemStatus.SCHEDULED, when=app.clock.now())
    with app.db.session() as session:
        decision = app.policy.evaluate(
            session,
            kind=ActionKind.SOCIAL_POST,
            channel="bluesky",
            audience=None,
            when=app.clock.now() + timedelta(hours=2),
        )
        assert not decision.allowed
        assert "cap reached" in decision.reasons[0]
        later = app.policy.evaluate(
            session,
            kind=ActionKind.SOCIAL_POST,
            channel="bluesky",
            audience=None,
            when=app.clock.now() + timedelta(days=2),
        )
        assert later.allowed
        moment = app.policy.evaluate(
            session,
            kind=ActionKind.SOCIAL_POST,
            channel="bluesky",
            audience=None,
            when=app.clock.now() + timedelta(hours=2),
            enforce_volume=False,
        )
        assert moment.allowed


def test_audience_cooldown(app):
    add_item(
        app,
        kind=ActionKind.EMAIL_CAMPAIGN,
        channel="newsletter",
        audience="customers",
        status=ItemStatus.PUBLISHED,
        when=app.clock.now() - timedelta(days=2),
    )
    with app.db.session() as session:
        decision = app.policy.evaluate(
            session,
            kind=ActionKind.EMAIL_CAMPAIGN,
            channel="newsletter",
            audience="customers",
            when=app.clock.now() + timedelta(days=8),
        )
        assert decision.allowed  # outside 7-day cooldown but also outside 7-day cap window
        blocked = app.policy.evaluate(
            session,
            kind=ActionKind.EMAIL_CAMPAIGN,
            channel="newsletter",
            audience="customers",
            when=app.clock.now() + timedelta(days=1),
        )
        assert not blocked.allowed
        assert any("audience 'customers'" in r for r in blocked.reasons)


def test_rejected_items_do_not_count(app):
    add_item(app, status=ItemStatus.REJECTED, when=app.clock.now())
    with app.db.session() as session:
        decision = app.policy.evaluate(
            session, kind=ActionKind.SOCIAL_POST, channel="linkedin", audience=None, when=app.clock.now()
        )
        assert decision.allowed


def test_a_post_that_a_person_sends_counts_against_the_cap(app):
    add_item(app, status=ItemStatus.HANDED_OFF, when=app.clock.now())
    with app.db.session() as session:
        decision = app.policy.evaluate(
            session,
            kind=ActionKind.SOCIAL_POST,
            channel="bluesky",
            audience=None,
            when=app.clock.now() + timedelta(hours=2),
        )
    assert not decision.allowed and "cap reached" in decision.reasons[0]
