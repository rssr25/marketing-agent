"""A finished interview to test with, and a helper for its forms."""

from __future__ import annotations

import re
from datetime import date

from marketing_agent.onboarding.models import (
    Audience,
    BrandKit,
    DatedFact,
    FAQEntry,
    MarketingPlan,
    Metric,
    ModelChoice,
    Need,
    OnboardingState,
    Organization,
    PlannedChannel,
    PlannedMessage,
    PlannedMoment,
    PlannedPhase,
    PlannedVariable,
    ProductEvent,
    ProductMessage,
    ProductProfile,
    ProductUsage,
    Rejected,
    RetentionProgram,
    RetentionStage,
    RetentionStrategy,
    Sourced,
)

TODAY = date(2027, 3, 2)


def csrf_of(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, "no csrf token on page"
    return match.group(1)


def make_state() -> OnboardingState:
    profile = ProductProfile(
        name="KI Calendar",
        one_liner="A free advent calendar with an AI task behind each door.",
        description="A free calendar for secondary schools.",
        organization=Organization(
            name="Lab", website="https://calendar.example/", privacy_url="https://calendar.example/privacy"
        ),
        languages=["de"],
        timezone="Europe/Berlin",
        links={"home": "https://calendar.example/", "register": "https://calendar.example/register"},
        dates=[DatedFact(key="door_1", date=date(2027, 12, 1), what="first door", source="website")],
        facts=[Sourced(text="Taking part is free.", source="website https://calendar.example/")],
        audiences=[
            Audience(key="teachers", name="Teachers", who="secondary school teachers", role="gatekeeper"),
            Audience(key="students", name="Students", minors=True),
        ],
        usage=ProductUsage(
            rhythm="daily in December",
            channels=["email to teachers who opted in", "in-app notices"],
            sends_already=[ProductMessage(what="password reset", channel="email")],
            events=[
                ProductEvent(name="door completed", details="which door, when"),
                ProductEvent(name="badge earned"),
            ],
        ),
        claims=["Free for every school."],
        faq=[FAQEntry(question="Is it free?", answer="Yes.")],
        voice="Warm and plain.",
    )
    plan = MarketingPlan(
        strategy="Teachers first: they bring whole classes.",
        channels=[
            PlannedChannel(name="Instagram", kind="social", network="instagram", why="Teachers browse it"),
            PlannedChannel(
                name="newsletter",
                kind="email",
                network="email",
                audiences=["teachers", "students", "ghosts"],
                why="Opted-in teachers",
            ),
            PlannedChannel(name="press", kind="press", network="newspaper", why="Local papers"),
        ],
        phases=[
            PlannedPhase(
                name="build",
                start=date(2027, 3, 1),
                end=date(2027, 8, 31),
                goal="Grow the teacher list",
                why="Teachers plan early",
                channels=["Instagram", "press", "tiktok"],
                weekly_budget={"social_post": 2, "outreach": 1, "podcast": 1},
            ),
            PlannedPhase(
                name="announce",
                start=date(2027, 8, 15),
                end=date(2027, 11, 30),
                goal="Registrations",
                channels=["Instagram", "newsletter"],
                weekly_budget={"social_post": 3, "email_campaign": 1},
            ),
            PlannedPhase(name="broken", start=date(2027, 12, 5), end=date(2027, 12, 1), goal="x"),
        ],
        moments=[
            PlannedMoment(
                id="Door 1!",
                date=date(2027, 12, 1),
                time="07:30",
                title="Door 1 is open",
                brief="Say what is behind the first door.",
                why="The start everyone waits for",
                channels=["Instagram", "newsletter"],
                cta_link="home",
            ),
            PlannedMoment(
                id="mail-only",
                date=date(2027, 11, 1),
                title="Reminder",
                channels=["newsletter"],
                audience="students",
            ),
            PlannedMoment(
                id="late",
                date=date(2027, 10, 1),
                time="7.30",
                title="Late",
                channels=["Instagram"],
                cta_link="nowhere",
            ),
        ],
        metrics=[Metric(name="registrations", how="export by source", target="500 classes")],
        needs=[Need(what="Photos of classes", why="Posts need pictures", impact="high", category="content")],
    )
    retention = RetentionStrategy(
        retained="A class is kept when it opens doors until the 24th.",
        stages=[
            RetentionStage(
                audience="teachers",
                stage="registered, no door opened",
                how_to_tell="no door completed by the class",
                lever="message",
            ),
            RetentionStage(audience="students", stage="stopped after a few doors", lever="product"),
        ],
        programs=[
            RetentionProgram(
                name="Students | streak",
                audience="students",
                channel="Push notification",
                events=["door completed"],
                priority=1,
            ),
            RetentionProgram(name="Lost", audience="ghosts", channel="email"),
            RetentionProgram(
                name="Door still open",
                audience="students",
                channel="in-app",
                trigger="a door is open and not completed",
                events=["door completed"],
                messages=[
                    PlannedMessage(when="one day before a door closes", says="Which door is still open")
                ],
                variables=[PlannedVariable(name="Door Number", means="the open door", example="7")],
                link="leaderboard",
                holdout_percent=0,
                priority=2,
            ),
            RetentionProgram(
                name="Class progress",
                audience="teachers",
                channel="email",
                trigger="every Friday in December",
                events=["Door completed", "class finished"],
                consent="opt-in at registration",
                metric="share of classes that complete door 24",
                link="https://calendar.example/register",  # the address instead of its key
                messages=[PlannedMessage(when="Friday", says="How far the class got this week")],
                priority=1,
            ),
            RetentionProgram(name="Silent", audience="teachers", channel="email"),
        ],
        not_sending=[Rejected(message="A daily reminder to every student", why="Children under 16")],
        product_changes=["Show each class's progress on the teacher's page"],
        unknowns=["Where classes stop: a count per door would tell"],
    )
    return OnboardingState(
        model=ModelChoice(provider="openrouter", model="vendor/model", key_variable="OPENROUTER_API_KEY"),
        profile=profile,
        plan=plan,
        retention=retention,
        interview_done=True,
        brand=BrandKit(provided=False),
    )
