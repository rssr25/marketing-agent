"""How much the planner may plan, for which days: it runs every day and looks two weeks ahead."""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select

from marketing_agent.clock import to_local
from marketing_agent.config import CapRule
from marketing_agent.db import ItemRow
from marketing_agent.knowledge import Asset
from marketing_agent.llm.fake import FakeProvider
from marketing_agent.models import ActionKind, CheckReport, Content, Issue, ItemStatus, Severity
from marketing_agent.pipeline import Pipeline
from marketing_agent.season import Moment, Phase, SeasonPlan
from tests.conftest import T0, add_item

TUESDAY = T0.date()  # 2 March 2027


@pytest.fixture(params=["soonest first", "latest first"])
def eager(monkeypatch, request) -> list[dict[str, Any]]:
    """A planner that would write on every channel and to somebody every day. Returns what it was told."""
    told: list[dict[str, Any]] = []

    def answer(_self: FakeProvider, context: dict[str, Any]) -> dict[str, Any]:
        told.append(context)
        actions = []
        for n in range(15):
            day = date.fromisoformat(context["today"][:10]) + timedelta(days=n)
            for hour, channel in enumerate(("linkedin", "bluesky", "outreach"), 10):
                kind = "outreach" if channel == "outreach" else "social_post"
                when = f"{day}T{hour}:00"
                action = {"kind": kind, "channel": channel, "language": "en", "scheduled_for": when}
                actions.append(action | {"intent": f"{channel} {day}", "reason": "the plan"})
        return {"actions": actions if request.param == "soonest first" else actions[::-1]}

    monkeypatch.setattr(FakeProvider, "_planner", answer)
    return told


def plan_of(app, *phases: Phase, moments: tuple[Moment, ...] = ()) -> None:
    app.season = SeasonPlan(campaign="test", phases=list(phases), moments=list(moments))
    app.cfg.policy.max_new_items_per_run = 100
    app.cfg.policy.caps = []
    app.cfg.policy.quiet_hours = None


def phase(start: date, end: date, channels: tuple[str, ...] = (), **budget: int) -> Phase:
    return Phase(name=f"from {start}", start=start, end=end, channels=list(channels), weekly_budget=budget)


def planned(app) -> list[tuple[str, str, date]]:
    with app.db.session() as session:
        rows = session.scalars(select(ItemRow).where(ItemRow.kind != ActionKind.RETENTION_MESSAGE.value))
        return sorted((r.kind, r.channel, to_local(r.scheduled_for, app.tz).date()) for r in rows)


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def test_a_week_gets_its_budget_and_no_more_however_often_the_planner_runs(app, eager):
    plan_of(app, phase(date(2027, 1, 1), date(2027, 12, 31), social_post=3, outreach=1))
    for _ in range(15):
        Pipeline(app).planner.run()
        app.clock.advance(days=1)
    weeks = Counter((kind, monday(day)) for kind, _, day in planned(app))
    whole = [monday(TUESDAY) + timedelta(weeks=n) for n in (1, 2, 3)]
    assert [weeks["social_post", week] for week in whole] == [3, 3, 3]
    assert [weeks["outreach", week] for week in whole] == [1, 1, 1]
    assert max(weeks.values()) == 3


def test_a_week_is_planned_as_a_whole_and_then_left_alone(app, eager):
    plan_of(app, phase(date(2027, 1, 1), date(2027, 12, 31), social_post=3))
    Pipeline(app).planner.run()  # in sight: until Tuesday the 16th
    days = [day for _, _, day in planned(app)]
    assert {monday(day) for day in days} == {date(2027, 3, 1), date(2027, 3, 8)}
    assert TUESDAY not in days  # someone has to read it first
    Pipeline(app).planner.run()
    assert len(eager) == 1  # nothing is left to plan, so the model is not asked again


def test_each_day_belongs_to_its_own_phase(app, eager):
    before = phase(date(2027, 1, 1), date(2027, 3, 7), ("linkedin",), social_post=3)
    closed = phase(date(2027, 3, 8), date(2027, 3, 14))
    after = phase(date(2027, 3, 15), date(2027, 12, 31), ("bluesky",), social_post=2)
    plan_of(app, before, closed, after)
    for _ in range(8):
        Pipeline(app).planner.run()
        app.clock.advance(days=1)
    posts = Counter((channel, monday(day)) for _, channel, day in planned(app))
    assert posts == {("linkedin", date(2027, 3, 1)): 3, ("bluesky", date(2027, 3, 15)): 2}
    assert [week["phase"]["name"] for told in eager for week in told["weeks"]] == [before.name, after.name]


def test_a_late_start_does_not_cram_the_week_into_its_last_days(app, eager):
    plan_of(app, phase(date(2027, 1, 1), date(2027, 12, 31), social_post=5))
    app.clock.advance(days=4)  # Saturday
    Pipeline(app).planner.run()
    assert Counter(monday(day) for _, _, day in planned(app)) == {date(2027, 3, 1): 1, date(2027, 3, 8): 5}


def test_a_message_that_needs_help_keeps_its_place(app, eager):
    plan_of(app, phase(date(2027, 1, 1), date(2027, 3, 7), social_post=2))
    add_item(app, status=ItemStatus.NEEDS_ATTENTION, when=T0 + timedelta(days=1))
    add_item(app, status=ItemStatus.FAILED, when=T0 + timedelta(hours=1))
    Pipeline(app).planner.run()
    assert len(planned(app)) == 2 and not eager


def test_a_week_counts_what_is_in_it_already(app, eager):
    day = {
        "date": TUESDAY + timedelta(days=2),
        "channels": ["linkedin"],
        "brief": "Open house",
        "title": "Open",
    }
    whole_year = phase(date(2027, 1, 1), date(2027, 3, 7), social_post=4)
    plan_of(app, whole_year, moments=(Moment(id="open-house", **day),))
    add_item(app, status=ItemStatus.PUBLISHED, when=T0 - timedelta(days=1))
    add_item(app, status=ItemStatus.HANDED_OFF, when=T0 - timedelta(hours=3))
    add_item(app, status=ItemStatus.REJECTED, when=T0 + timedelta(days=1))  # its place is free again
    created = Pipeline(app).planner.run().created
    with app.db.session() as session:
        sources = Counter(session.get_one(ItemRow, item).brief["source"] for item in created)
    assert sources == {"moment": 1, "planner": 1, "retention": 1}


def test_what_nobody_decided_on_is_let_go(app, eager):
    plan_of(app, phase(date(2027, 1, 1), date(2027, 12, 31), social_post=1))
    old = T0 - timedelta(days=5)
    overdue = add_item(app, when=old)
    lacking = {
        add_item(app, status=ItemStatus.NEEDS_ATTENTION, when=old): "media_required",
        add_item(app, status=ItemStatus.NEEDS_ATTENTION, when=old): "dead_link",
    }
    unwritten = add_item(app, status=ItemStatus.PLANNED, when=old)
    kept = [
        add_item(app, when=T0 - timedelta(days=2)),
        add_item(app, status=ItemStatus.SCHEDULED, when=old),  # approved: the publisher asks for a new time
        add_item(app, kind=ActionKind.RETENTION_MESSAGE, channel="product", when=old),  # has no day
        add_item(app, status=ItemStatus.FAILED, when=old),
    ]
    with app.db.session() as session:
        for item, code in lacking.items():
            report = CheckReport(
                issues=[Issue(code=code, severity=Severity.ERROR, message="It will not do.")]
            )
            session.get_one(ItemRow, item).check_report = report.model_dump(mode="json")
        session.get_one(ItemRow, unwritten).content = None
        session.get_one(ItemRow, kept[-1]).publish_attempts = 3
        before = [session.get_one(ItemRow, item).status for item in kept[:2] + kept[3:]]
    result = Pipeline(app).planner.run()
    assert set(result.let_go) == {overdue, *lacking, unwritten}
    with app.db.session() as session:
        assert [session.get_one(ItemRow, item).status for item in kept[:2] + kept[3:]] == before
        told = Counter(item.get("cancelled_because") for item in eager[0]["recent_items"])
        lacked = ("nobody said OK", "nobody gave it a picture", "nobody put it right", "it was not written")
        assert [told[f"{what} in time"] for what in lacked] == [1, 1, 1, 1]
        app.approvals.restore(session, overdue, "me")
        assert session.get_one(ItemRow, overdue).status == ItemStatus.PENDING_APPROVAL.value


def test_the_planner_knows_which_channel_needs_pictures_and_what_there_is(make_app, eager):
    insta = {"kind": "social", "type": "console", "language": "en", "settings": {"network": "instagram"}}
    app = make_app({"channels": {"insta": insta}})
    plan_of(app, phase(date(2027, 1, 1), date(2027, 12, 31), social_post=1))
    kiln = Asset(id="kiln", url="https://example.org/kiln.jpg", alt={"en": "Our kiln at night"})
    app.kb.assets[:] = [kiln, Asset(id="bowl", url="https://example.org/bowl.jpg", alt="A bowl")]
    waiting, when = Content(body="Hot", media=[kiln.media("en")]), app.clock.now() + timedelta(days=2)
    add_item(app, channel="insta", content=waiting, when=when)
    Pipeline(app).planner.run()
    channels = {channel["name"]: channel for channel in eager[0]["channels"]}
    assert "needs_a_picture" not in channels["linkedin"] and channels["insta"]["needs_a_picture"]
    free_from = to_local(when, app.tz).date() + timedelta(days=14)
    assert channels["insta"]["pictures"] == [
        {"shows": "Our kiln at night", "free_from": free_from.isoformat()},
        {"shows": "A bowl"},
    ]


def test_a_mailing_list_is_offered_only_when_its_readers_are_due(app, eager):
    def told(*moments: Moment) -> tuple[list[str] | None, list[int | None]]:
        """The days offered for the newsletter, and the emails left in each week."""
        eager.clear()
        year = date(2027, 1, 1), date(2027, 12, 31)
        plan_of(app, phase(*year, outreach=3, email_campaign=1), moments=moments)
        app.cfg.policy.caps = [CapRule(channel="newsletter", kind="email_campaign", max_items=1, per_days=28)]
        Pipeline(app).planner.run()
        offered = {channel["name"]: channel.get("days") for channel in eager[0]["channels"]}
        left = [week["budget_left"].get("email_campaign") for week in eager[0]["weeks"]]
        with app.db.session() as session:
            session.execute(delete(ItemRow).where(ItemRow.kind != ActionKind.EMAIL_CAMPAIGN.value))
        return offered.get("newsletter"), left

    march = [f"2027-03-{day:02}" for day in (3, 4, 5, 8, 9, 10, 11, 12)]  # this setup sends none on weekends
    assert told() == (march, [1, 1])
    to = {"channels": ["newsletter"], "audience": "leads"}
    soon = Moment(id="day", date=date(2027, 4, 5), title="The day", brief="It is here.", **to)
    assert told(soon) == (march[:3], [1, None])  # not an item yet, but certain
    to = {"channel": "newsletter", "audience": "leads", "when": T0 - timedelta(days=5)}
    add_item(app, kind=ActionKind.EMAIL_CAMPAIGN, status=ItemStatus.PUBLISHED, **to)
    assert told() == (None, [None, None])
