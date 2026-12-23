"""The dashboard's words: what a person reads in place of the system's own names."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from marketing_agent.config import CapRule
from marketing_agent.models import ActionKind
from marketing_agent.pipeline import JOBS
from marketing_agent.retention import TemplateSpec, TemplateVariable
from marketing_agent.season import Moment, Phase, SeasonPlan
from marketing_agent.web import words
from marketing_agent.web.skyline import skyline


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("after site_added, once", "after site added, once"),
        ("see https://example.org/a_b?c_d=e_f or mail my_name@example.org", None),  # addresses stay
        ("snake_case_name.", "snake case name."),
        ("A normal sentence.", None),
    ],
)
def test_internal_names_lose_their_underscores(text, expected):
    assert words.plain(text) == (expected or text)


def test_placeholders_read_like_their_example():
    spec = TemplateSpec(
        program="p",
        program_name="P",
        message="m",
        when="",
        says="",
        channel="in_app",
        audience="users",
        minors=False,
        variables=[TemplateVariable(name="open_until", means="last day", example="24 December")],
    )
    assert words.plain("open until {open_until} or {{ open_until }}", spec) == (
        "open until 24 December or 24 December"
    )
    assert words.plain("hello {other_name}", spec) == "hello {other name}"  # not one of its variables


def test_a_title_is_short_and_has_no_link():
    assert words.short("Read this: https://example.org/a?utm_source=x") == "Read this"
    long = "One sentence that goes on for so long that no list would ever want to show all of it at once."
    assert words.short(long) == (
        "One sentence that goes on for so long that no list would ever want to show all…"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("it needs no battery", "It needs no battery."),
        ("Does it?", "Does it?"),
        ("They said \u201cno.\u201d", "They said \u201cno.\u201d"),
        ("It ends here (or not!)", "It ends here (or not!)"),
        ("It has a note (short)", "It has a note (short)."),
        ("  ", ""),
    ],
)
def test_a_whole_sentence(text, expected):
    assert words.full(text) == expected


def test_channels_are_named_as_people_know_them(make_app):
    app = make_app(
        {
            "channels": {
                "linkedin_de": {"kind": "social", "type": "console", "settings": {"network": "linkedin"}},
                "own-blog": {"kind": "social", "type": "console", "settings": {}},
            }
        }
    )
    assert words.place(app.cfg, "bluesky") == "Bluesky"
    assert words.place(app.cfg, "linkedin_de") == "LinkedIn (linkedin de)"  # there are two of them
    assert words.place(app.cfg, "own-blog") == "Own blog"
    assert words.place(app.cfg, "product") == "Your product"
    assert words.what(app.cfg, ActionKind.SOCIAL_POST.value, "bluesky") == "Bluesky post"
    assert words.what(app.cfg, ActionKind.EMAIL_CAMPAIGN.value, "newsletter") == "Email"
    assert words.what(app.cfg, ActionKind.OUTREACH.value, "outreach") == "Personal email"


@pytest.mark.parametrize(
    ("what", "expected"),
    [
        ("LinkedIn post", "this LinkedIn post"),
        ("X post", "this X post"),
        ("Email from your product", "this email from your product"),
        ("SMS from your product", "this SMS from your product"),
    ],
)
def test_a_message_inside_a_sentence(what, expected):
    assert words.this(what) == expected


def test_times_are_said_the_way_people_say_them():
    tz, now = ZoneInfo("Europe/Berlin"), datetime(2027, 3, 2, 9, 0, tzinfo=UTC)
    assert words.moment(now + timedelta(hours=1), tz, now) == "today, 11:00"
    assert words.moment(now + timedelta(days=1), tz, now) == "tomorrow, 10:00"
    assert words.moment(now - timedelta(days=1), tz, now) == "yesterday, 10:00"
    assert words.day(date(2027, 3, 9), date(2027, 3, 2)) == "Tue 9 Mar"
    assert words.day(date(2028, 3, 9), date(2027, 3, 2)) == "Thu 9 Mar 2028"
    assert [words.span(timedelta(seconds=s)) for s in (1, 80, 200, 7200, 200_000)] == [
        "1 second",
        "80 seconds",
        "3 minutes",
        "2 hours",
        "2 days",
    ]


@pytest.mark.parametrize(
    ("cron", "expected"),
    [
        (None, "only when you ask"),
        ("*/15 * * * *", "every 15 minutes"),
        ("0 * * * *", "every hour"),
        ("30 2 * * *", "every day at 02:30"),
        ("0 8 * * mon", "Mondays at 08:00"),
        ("0 8 * * 0,3", "Mondays and Thursdays at 08:00"),  # APScheduler counts from Monday = 0
        ("0 8 * * mon-fri", "Monday to Friday at 08:00"),
        ("0 8 1 * *", "on day 1 of every month at 08:00"),
        ("0 8-18/2 * * *", "on the schedule 0 8-18/2 * * *"),  # too special for words
    ],
)
def test_schedules_in_words(cron, expected):
    assert words.schedule(cron) == expected


@pytest.mark.parametrize(
    ("job", "summary", "expected"),
    [
        ("plan", {"created": 3, "skipped": 1}, "planned 3 messages, dropped 1 the rules do not allow"),
        ("plan", {"created": 0, "let_go": 2}, "let 2 go whose day had passed"),
        ("plan", {"created": 0}, "had nothing to add"),
        ("prepare", {"submitted": 1, "needs_attention": 2}, "wrote 1 message, 2 need your help"),
        ("prepare", {}, "had nothing to write"),
        ("publish", {"paused": True}, "sent nothing: publishing is paused"),
        ("publish", {"published": 2, "failed": 1}, "sent 2 messages, 1 did not go out"),
        ("publish", {"missed": 1}, "gave 1 back whose day had passed"),
        ("signals", {"signups": 40, "email_stats": 2}, "collected 42 numbers"),
        ("scout", {"added": 0}, "found nothing new"),
    ],
)
def test_what_a_run_did_in_one_line(job, summary, expected):
    assert words.outcome(job, "ok", summary, None) == expected


@pytest.mark.parametrize(
    ("days", "often"),
    [(1, "a day"), (7, "a week"), (14, "every 2 weeks"), (30, "a month"), (80, "every 80 days")],
)
def test_how_often_a_list_gets_an_email(days, often):
    assert words.rhythm(days) == f"at most one email {often}"


@pytest.mark.parametrize(
    ("budget", "emails", "expected"),
    [
        ({"social_post": 3, "email_campaign": 1}, None, "3 posts and 1 email a week"),
        ({"social_post": 3, "email_campaign": 1}, 1.5, "3 posts and 1 email a week"),  # three lists, one each
        ({"social_post": 3, "email_campaign": 1}, 0.5, "3 posts a week, an email every 2 weeks"),
        (
            {"social_post": 1, "email_campaign": 1, "outreach": 1},
            0.25,
            "1 post and 1 personal email a week, an email a month",
        ),
        ({"email_campaign": 1}, 7 / 80, "an email every 80 days"),
        ({"email_campaign": 3}, 1.0, "1 email a week"),
        ({"social_post": 2, "email_campaign": 1}, 0, "2 posts a week"),  # no mailing list in this phase
        ({"social_post": 0}, 0.5, ""),
    ],
)
def test_a_phase_promises_no_more_emails_than_its_lists_get(budget, emails, expected):
    assert words.per_week(budget, emails) == expected


def test_a_run_that_failed_says_why():
    assert words.outcome("plan", "error", {}, "no key") == "did not finish: no key"


def test_every_job_and_log_entry_has_words():
    """A new job or log entry without words would show its internal name."""
    assert set(JOBS) == set(words.JOB_NOW) == set(words.JOB_BUTTON)
    assert set(JOBS) == {job for _, jobs, _ in words.TEAM for job in jobs}
    package = Path(words.__file__).parents[1]
    code = "".join(p.read_text(encoding="utf-8") for p in package.rglob("*.py"))
    recorded = set(re.findall(r'audit\.record\(\s*\w+,\s*[^,]+,\s*"([a-z_]+\.[a-z_]+)"', code))
    recorded |= set(re.findall(r'"(item\.[a-z_]+)"', code)) - {"item.html"}
    assert len(recorded) > 20
    assert {e for e in recorded if words.event(e) == e.replace(".", " ").replace("_", " ")} == set()


# --------------------------------------------------------------------------- the year as a picture


def phase(name: str, start: date, end: date, **weekly: int) -> Phase:
    return Phase(name=name, start=start, end=end, weekly_budget=weekly, channels=["linkedin_de"])


def test_the_year_is_as_wide_as_it_is_long_and_as_tall_as_it_is_busy():
    season = SeasonPlan(
        campaign="Year",
        phases=[
            phase("busy", date(2027, 4, 1), date(2027, 4, 30), social_post=4, email_campaign=1),
            phase("calm", date(2027, 3, 1), date(2027, 3, 31), social_post=1),
        ],
        moments=[
            Moment(id="m", date=date(2027, 4, 10), title="site_added day", brief="", channels=["linkedin_de"])
        ],
    )
    year = skyline(season, date(2027, 3, 15), words.places({"linkedin_de": "linkedin"}))
    assert year is not None
    calm, busy = year.blocks
    assert (calm.name, calm.state, calm.height) == ("calm", "now", 20.0)
    assert (busy.name, busy.state, busy.height) == ("busy", "next", 100.0)
    assert calm.dates == "1 Mar to 31 Mar" and calm.places == ["LinkedIn"]
    assert busy.per_week == "4 posts and 1 email a week"
    assert calm.left == 0 and busy.left == calm.width and round(calm.width + busy.width) == 100
    assert [name for _, name in year.months] == ["Mar", "Apr"]
    assert year.flags[0].title == "site added day" and not year.flags[0].past
    assert skyline(SeasonPlan(campaign="Empty"), date(2027, 3, 15), str) is None
    letter = CapRule(channel="news", kind="email_campaign", max_items=1, per_days=28)
    season.phases[0].channels.append("news")
    year = skyline(season, date(2027, 3, 15), str, lists=["news"], caps=[letter])
    assert year is not None and year.blocks[1].per_week == "4 posts a week, an email a month"
