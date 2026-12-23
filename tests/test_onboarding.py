from __future__ import annotations

import datetime as dt
import re
import stat
from datetime import date
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select
from typer.testing import CliRunner

from marketing_agent.app import App
from marketing_agent.cli import app as cli
from marketing_agent.config import LLMProviderConfig, load_config
from marketing_agent.db import ItemRow
from marketing_agent.errors import OnboardingError, ReplyCutOff
from marketing_agent.knowledge import load_knowledge
from marketing_agent.llm import build_provider
from marketing_agent.onboarding.agent import Onboarder, build_onboarding_provider, tidy_profile
from marketing_agent.onboarding.models import (
    Answer,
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
    Question,
    Rejected,
    RetentionProgram,
    RetentionStage,
    RetentionStrategy,
    Sourced,
)
from marketing_agent.onboarding.project import create_project, render_project
from marketing_agent.onboarding.sources import SourceText
from marketing_agent.onboarding.store import OnboardingStore, env_values, safe_filename, set_env_values
from marketing_agent.onboarding.web import create_onboarding_app
from marketing_agent.pipeline import Pipeline
from marketing_agent.retention import load_retention
from marketing_agent.season import load_season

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


# --------------------------------------------------------------------------- agent


def test_onboarder_drafts_a_profile_asks_and_plans():
    provider = build_onboarding_provider(ModelChoice(provider="offline"), None)
    agent = Onboarder(provider, today=TODAY)
    texts = [
        SourceText("website", "https://example.org/", "Welcome. Join now.", "Example"),
        SourceText("description", "your description", "Calendar for classes. It is free."),
    ]
    profile = agent.draft_profile(texts)
    assert profile.name == "Calendar for classes. It is free."
    assert profile.links == {"home": "https://example.org/"}
    sent = provider.calls[0]["context"]["sources"]  # type: ignore[attr-defined]
    assert [s["kind"] for s in sent] == ["description", "website"]

    question = profile.open_questions[0]
    answers = [Answer(question_id=question.id, question=question.question, answer="500 classes")]
    updated = agent.apply_answer(profile, answers)
    assert question.id not in {q.id for q in updated.open_questions}
    assert any(f.text == "500 classes" and f.source == "interview" for f in updated.facts)

    plan = agent.draft_plan(updated, brand=BrandKit(provided=False), answers=answers)
    assert plan.phases and plan.channels and plan.moments

    strategy = agent.draft_retention(updated, answers=answers)
    assert strategy.programs and strategy.not_sending
    sent = provider.calls[-1]["context"]  # type: ignore[attr-defined]
    assert sent["profile"]["usage"]["events"] == [{"name": "signed up", "details": "when", "source": ""}]
    assert sent["interview"][0]["answer"] == "500 classes" and "previous_strategy" not in sent

    agent.draft_retention(updated, answers=answers, feedback="No emails on Sundays", previous=strategy)
    revised = provider.calls[-1]  # type: ignore[attr-defined]
    assert revised["context"]["feedback_on_previous_strategy"] == "No emails on Sundays"
    assert revised["context"]["previous_strategy"]["programs"][0]["name"] == "First task"
    assert "Revise it accordingly" in revised["system"]


def test_onboarder_needs_something_to_read():
    agent = Onboarder(build_onboarding_provider(ModelChoice(provider="offline"), None), today=TODAY)
    with pytest.raises(OnboardingError, match="nothing to read"):
        agent.draft_profile([])


def test_tidy_profile_makes_keys_usable_and_drops_questions_already_asked():
    profile = ProductProfile(
        name="X",
        languages=["DE", "de", "english", "e1"],
        timezone="Mars/Base",
        links={"Home Page": "https://x.example", "bad": "javascript:alert(1)", "rel": "/about"},
        audiences=[Audience(key="", name="Teachers"), Audience(key="teachers", name="Teachers again")],
        open_questions=[
            Question(id="goals", question="Goals?", priority=2),
            Question(id="dates", question="Dates?", priority=1),
            Question(id="again", question="What do you want?", priority=1),
        ],
        hashtags=["#ki", " ", "x"],
    )
    asked = [
        Answer(question_id="goals", question="Goals?"),
        Answer(question_id="q9", question="What do you want?"),
    ]
    tidy = tidy_profile(profile, asked)
    assert tidy.languages == ["de", "en"]
    assert tidy.timezone == ""
    assert tidy.links == {"home_page": "https://x.example"}
    assert [a.key for a in tidy.audiences] == ["teachers", "teachers_2"]
    assert [q.id for q in tidy.open_questions] == ["dates"]
    assert tidy.hashtags == ["ki", "x"]


def test_provider_choices_need_a_model_and_a_key():
    with pytest.raises(OnboardingError, match="choose a model"):
        build_onboarding_provider(ModelChoice(provider="openrouter"), "key")
    with pytest.raises(OnboardingError, match="API key"):
        build_onboarding_provider(ModelChoice(provider="openrouter", model="vendor/model"), None)
    provider = build_onboarding_provider(ModelChoice(provider="openrouter", model="vendor/model"), "key")
    assert provider.base_url == "https://openrouter.ai/api/v1"  # type: ignore[attr-defined]
    assert provider.config.max_tokens == 24_000
    assert provider.config.timeout_seconds == 900
    roomy = ModelChoice(provider="openrouter", model="vendor/model", max_tokens=48_000)
    assert build_onboarding_provider(roomy, "key").config.max_tokens == 48_000


# --------------------------------------------------------------------------- project files


def test_render_project_reports_what_it_adjusted(tmp_path: Path):
    draft = render_project(make_state(), OnboardingStore(tmp_path), today=TODAY)
    text = "\n".join(draft.warnings)
    for expected in (
        "audience students includes children under 16",
        "audience 'ghosts' is not in the profile",
        "unknown channel 'tiktok' left out",
        "budget kind 'podcast' left out",
        "phases 'build' and 'announce' overlap",
        "phase 'broken' ends before it starts",
        "email channel newsletter left out",
        "no usable channel",
        "time '7.30' is not HH:MM",
        "link 'nowhere' is not in the profile",
        "retention program 'Students | streak': push to students, an audience with children under 16, "
        "left out",
        "retention program 'Silent': no messages, left out",
        "retention program 'Door still open': link 'leaderboard' is not among the known links; no button",
        "retention program 'Lost': audience 'ghosts' is not in the profile, left out",
    ):
        assert expected in text, expected
    assert "press" not in text


def test_checklist_puts_high_impact_first_and_done_last(tmp_path: Path):
    draft = render_project(make_state(), OnboardingStore(tmp_path), today=TODAY)
    items = draft.checklist
    whats = [i.what for i in items]
    assert items[-1].what == "Access to a language model" and items[-1].done
    open_impacts = [i.impact for i in items if not i.done]
    assert open_impacts == sorted(open_impacts, key=["high", "medium", "low"].index)
    assert "Photos or images for Instagram" in whats
    assert "The teachers list for newsletter, with a consent record for every address" in whats
    assert "Legal details in knowledge/facts.yaml: imprint page, contact email, postal address" in whats
    progress = next(i for i in items if i.what == "The product runs the retention program 'Class progress'")
    assert progress.impact == "high" and progress.category == "data"
    assert progress.why == (
        "It runs on Door completed, class finished; the product does not record class finished yet. The "
        "product sends the approved templates (email) to teachers (opt-in at registration), leaves out 10% "
        "of them as a comparison group, and reports share of classes that complete door 24 for both groups "
        "(retention.yaml, docs/retention.md)."
    )
    door = next(i for i in items if i.what == "The product runs the retention program 'Door still open'")
    assert door.impact == "medium" and "without a comparison group its effect cannot be measured" in door.why
    assert "It fills in door_number for each person." in door.why
    assert door.why.endswith("name it as cta_link in retention.yaml.")  # its link was unknown: no button yet
    hand_off = next(i for i in items if i.what.startswith("A way for the product to receive approved"))
    assert (hand_off.what, hand_off.impact) == (
        "A way for the product to receive approved message templates (product)",
        "high",
    )
    assert not any("streak" in w or "Lost" in w for w in whats)
    assert "Contacts for press: editors, schools, partners" in whats
    assert "Photos of classes" in whats
    assert "- [x] **Access to a language model**" in draft.files["NEXT-STEPS.md"]


def test_created_project_loads_and_keeps_the_reasons(tmp_path: Path):
    store = OnboardingStore(tmp_path / "proj")
    set_env_values(store.env_file, {"OPENROUTER_API_KEY": "sk-test"})
    written = create_project(make_state(), store, today=TODAY)
    assert {"config.yaml", "season.yaml", "NEXT-STEPS.md", ".env"} <= set(written)
    env = env_values(store.env_file)
    assert env["OPENROUTER_API_KEY"] == "sk-test" and len(env["MA_SECRET_KEY"]) > 20

    cfg = load_config(store.root / "config.yaml", env={"MA_SECRET_KEY": "x" * 32, "OPENROUTER_API_KEY": "k"})
    assert cfg.llm.providers["main"].type == "openrouter"
    assert cfg.llm.providers["main"].api_key == "k"
    assert cfg.llm.providers["main"].max_tokens == 24_000  # the limit chosen for the interview
    assert cfg.llm.providers["main"].timeout_seconds == 600  # room for a reasoning model
    assert set(cfg.channels) == {"instagram", "newsletter", "product"}
    assert (cfg.channels["product"].kind, cfg.channels["product"].type) == ("product", "console")
    assert cfg.policy.autonomy["retention_message"] == "one_tap"
    assert cfg.channels["instagram"].type == "console"
    assert cfg.channels["instagram"].settings == {"network": "instagram", "max_length": 2200}
    assert list(cfg.channels["newsletter"].audiences) == ["teachers"]
    assert cfg.checks.allowed_link_domains == ["calendar.example"]

    retention = load_retention(
        cfg.retention_file,
        languages=cfg.project.languages,
        channels={name: conf.kind for name, conf in cfg.enabled_channels().items()},
    )
    assert retention.hand_off == "product"
    assert [p.id for p in retention.programs] == ["class-progress", "door-still-open"]
    door_open = retention.programs[1]
    assert (door_open.channel, door_open.holdout_percent) == ("in_app", 0)
    assert [(v.name, v.example) for v in door_open.variables] == [("door_number", "7")]
    assert [(m.id, m.says) for m in door_open.messages] == [
        ("one-day-before-a-door-closes", "Which door is still open")
    ]
    assert retention.audiences["students"].minors and not retention.audiences["teachers"].minors
    assert "stage" not in (store.root / "retention.yaml").read_text()  # empty fields are left out

    season = load_season(cfg.season_file, channels=set(cfg.outbound_channels()))
    assert [p.name for p in season.phases] == ["build", "announce"]
    assert season.phases[0].channels == ["instagram"]
    assert season.phases[0].weekly_budget == {"social_post": 2, "outreach": 1}
    assert season.phases[0].why == "Teachers plan early"
    door = next(m for m in season.moments if m.id == "door-1")
    assert (door.audience, door.time, door.why) == (
        "teachers",
        dt.time(7, 30),
        "The start everyone waits for",
    )
    assert [m.id for m in season.moments] == ["late", "door-1"]

    kb = load_knowledge(cfg.knowledge_dir)
    assert kb.facts.facts == ["Taking part is free."]
    assert kb.facts.organization.imprint_url is None
    assert kb.facts.dates == {"door_1": date(2027, 12, 1)}
    assert set(kb.docs) == {"product", "audiences", "strategy", "retention"}
    assert "never by marketing email" in kb.docs["audiences"]
    assert "- How often they come back: daily in December" in kb.docs["product"]
    assert "- door completed: which door, when" in kb.docs["product"]
    assert "- password reset (email)" in kb.docs["product"]
    retention = kb.docs["retention"]
    assert "A class is kept when it opens doors until the 24th." in retention
    assert retention.index("### 1. Class progress") < retention.index("### 2. Door still open")
    assert "- Events: Door completed, class finished (not recorded yet: class finished)" in retention
    assert "- Comparison: none, so its effect cannot be measured" in retention
    assert "- Where the fix lies: the product itself" in retention
    assert "- A daily reminder to every student: Children under 16" in retention
    assert "streak" not in retention and "Lost" not in retention
    facts_text = (store.root / "knowledge/facts.yaml").read_text()
    assert '"Taking part is free."  # website https://calendar.example/' in facts_text
    assert "imprint_url: null  # fill in" in facts_text


def test_create_project_replaces_files_only_when_asked(tmp_path: Path):
    store = OnboardingStore(tmp_path / "proj")
    store.root.mkdir()
    (store.root / "config.yaml").write_text("mine")
    with pytest.raises(OnboardingError, match=r"config\.yaml"):
        create_project(make_state(), store, today=TODAY)
    assert (store.root / "config.yaml").read_text() == "mine"
    create_project(make_state(), store, today=TODAY, overwrite=True)
    assert "Drafted by marketing-agent onboarding" in (store.root / "config.yaml").read_text()


def test_brand_kit_is_copied_into_the_knowledge_base(tmp_path: Path):
    store = OnboardingStore(tmp_path / "proj")
    state = make_state()
    state.brand = BrandKit(
        provided=True,
        colors=["#123456"],
        fonts=["Inter"],
        notes="Never stretch the logo.",
        logo_url="https://calendar.example/logo.png",
    )
    state.brand.files = [store.save_upload(store.brand, "Logo Main.png", b"\x89PNG\r\n")]
    create_project(state, store, today=TODAY)
    assert (store.root / "knowledge/brand/Logo-Main.png").read_bytes() == b"\x89PNG\r\n"
    brand = (store.root / "knowledge/docs/brand.md").read_text()
    assert "#123456" in brand and "Never stretch the logo." in brand
    config = yaml.safe_load((store.root / "config.yaml").read_text())
    assert config["brand"] == {
        "name": "KI Calendar",
        "logo_url": "https://calendar.example/logo.png",
        "color": "#123456",
        "font": "Inter",
    }


def test_programs_lead_to_a_known_link(tmp_path: Path):
    draft = render_project(make_state(), OnboardingStore(tmp_path), today=TODAY)
    programs = {p["name"]: p for p in yaml.safe_load(draft.files["retention.yaml"])["programs"]}
    assert programs["Class progress"]["cta_link"] == "register"
    assert "cta_link" not in programs["Door still open"]


def test_env_file_is_updated_in_place_and_private(tmp_path: Path):
    env = tmp_path / ".env"
    env.write_text("# keep me\nOTHER=1\nOPENROUTER_API_KEY=old\n")
    set_env_values(env, {"OPENROUTER_API_KEY": "new", "MA_SECRET_KEY": "s"})
    assert env.read_text() == "# keep me\nOTHER=1\nOPENROUTER_API_KEY=new\nMA_SECRET_KEY=s\n"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    with pytest.raises(OnboardingError, match="single line"):
        set_env_values(env, {"OTHER": "a\nb"})


def test_uploaded_file_names_stay_in_their_folder():
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("..\\x\\Brand Guide.pdf") == "Brand-Guide.pdf"
    assert safe_filename(".env") == "env"
    assert safe_filename("") == "upload"


# --------------------------------------------------------------------------- the browser interview


@pytest.fixture
def setup(tmp_path: Path):
    root = tmp_path / "proj"
    client = TestClient(
        create_onboarding_app(root, today=lambda: TODAY), base_url="http://127.0.0.1", follow_redirects=False
    )
    return client, root


def test_walkthrough_creates_a_project_that_plans(setup, clock):
    client, root = setup
    assert client.get("/").headers["location"] == "/model"
    token = csrf_of(client.get("/model").text)
    response = client.post("/model", data={"provider": "offline", "csrf": token})
    assert response.headers["location"] == "/sources"

    response = client.post(
        "/sources",
        data={"description": "Advent calendar for classes. Free for schools.", "csrf": token},
        files={
            "documents": ("brief.md", b"# Brief\nTeachers register classes in November.", "text/markdown")
        },
    )
    assert response.headers["location"] == "/interview"
    revisit = client.get("/sources").text
    assert "What I read last time" in revisit and "drafts a new profile" in revisit
    page = client.get("/interview")
    assert "What do you want to achieve" in page.text
    first = re.search(r'name="question_id" value="([^"]+)"', page.text).group(1)  # type: ignore[union-attr]
    client.post(
        "/interview", data={"action": "answer", "question_id": first, "answer": "500 classes", "csrf": token}
    )
    second = re.search(r'name="question_id" value="([^"]+)"', client.get("/interview").text).group(1)  # type: ignore[union-attr]
    assert second != first
    client.post("/interview", data={"action": "skip", "question_id": second, "csrf": token})
    response = client.post(
        "/interview", data={"action": "done", "answer": "We also run a teacher webinar.", "csrf": token}
    )
    assert response.headers["location"] == "/brand"
    assert "Do you have a brand kit?" in client.get("/brand").text

    assert client.post("/brand", data={"action": "none", "csrf": token}).headers["location"] == "/plan"
    assert client.post("/plan", data={"csrf": token}).headers["location"] == "/plan"
    plan_page = client.get("/plan").text
    assert "linkedin" in plan_page and 'href="/retention"' in plan_page
    assert client.get("/review").headers["location"] == "/retention"
    assert "Draft the retention strategy" in client.get("/retention").text
    assert client.post("/retention", data={"csrf": token}).headers["location"] == "/retention"
    page = client.get("/retention").text
    assert "First task" in page and "A weekly digest" in page and "against 10% who get nothing" in page
    response = client.post("/retention", data={"feedback": "Fewer emails", "csrf": token})
    assert response.headers["location"] == "/retention"
    review = client.get("/review")
    assert review.status_code == 200 and "NEXT-STEPS.md" in review.text
    assert "knowledge/docs/retention.md" in review.text
    assert "The product runs the retention program &#39;First task&#39;" in review.text
    assert client.post("/create", data={"csrf": token}).headers["location"] == "/done"
    assert client.get("/done").status_code == 200

    state = OnboardingStore(root).load()
    assert state.retention_feedback == ["Fewer emails"]
    assert [a.skipped for a in state.answers] == [False, True, False]
    assert state.answers[-1].answer == "We also run a teacher webinar."
    assert {s.ref for s in state.sources} == {"your description", "brief.md"}
    assert "OPENROUTER" not in (root / ".onboarding/state.json").read_text()

    instance = App(load_config(root / "config.yaml"), clock=clock)
    instance.db.create_all()
    try:
        Pipeline(instance).planner.run()
        with instance.db.session() as session:
            rows = list(session.scalars(select(ItemRow).where(ItemRow.dedupe_key.like("moment:%"))))
        assert rows and rows[0].brief["reason"] == "The first post sets what people remember."
    finally:
        instance.close()


def test_a_change_to_the_profile_clears_the_plan_and_the_retention_strategy(setup):
    client, root = setup
    state = make_state()
    state.model = ModelChoice(provider="offline")
    OnboardingStore(root).save(state)
    assert state.step() == "review"
    token = csrf_of(client.get("/retention").text)
    response = client.post("/interview", data={"action": "note", "answer": "Teachers sign up", "csrf": token})
    assert response.headers["location"] == "/interview"
    after = OnboardingStore(root).load()
    assert after.plan is None and after.retention is None
    after.plan = state.plan
    assert after.step() == "retention"


def test_a_reply_cut_off_at_the_limit_says_where_to_raise_it(tmp_path: Path):
    provider = build_provider("onboarding", LLMProviderConfig(type="fake"))

    def cut_off(**kwargs):  # type: ignore[no-untyped-def]
        raise ReplyCutOff("onboarding: the reply was cut off at the limit of 24000 tokens")

    provider.complete = cut_off  # type: ignore[method-assign]
    root = tmp_path / "proj"
    client = TestClient(
        create_onboarding_app(root, today=lambda: TODAY, provider_factory=lambda choice, key: provider),
        base_url="http://127.0.0.1",
        follow_redirects=False,
    )
    state = make_state()
    state.retention = None
    OnboardingStore(root).save(state)
    token = csrf_of(client.get("/retention").text)
    page = client.post("/retention", data={"csrf": token})
    assert page.status_code == 400
    assert "Raise &#39;Longest reply&#39; in the model step" in page.text


def test_api_key_goes_to_the_env_file_only(tmp_path: Path):
    root = tmp_path / "proj"
    keys: list[str | None] = []

    def factory(choice: ModelChoice, key: str | None):
        keys.append(key)
        return build_provider("test", LLMProviderConfig(type="fake"))

    client = TestClient(
        create_onboarding_app(root, provider_factory=factory),
        base_url="http://127.0.0.1",
        follow_redirects=False,
    )
    token = csrf_of(client.get("/model").text)
    response = client.post(
        "/model",
        data={
            "provider": "openrouter",
            "model": "vendor/model",
            "api_key": "sk-or-123",
            "max_tokens": "32000",
            "csrf": token,
        },
    )
    assert response.status_code == 303
    assert '"max_tokens": 32000' in (root / ".onboarding/state.json").read_text()
    assert 'value="32000"' in client.get("/model").text
    assert env_values(root / ".env")["OPENROUTER_API_KEY"] == "sk-or-123"
    assert "sk-or-123" not in (root / ".onboarding/state.json").read_text()
    assert keys == ["sk-or-123"]
    assert "key saved" in client.get("/model").text


def test_model_step_reports_a_missing_key(setup):
    client, root = setup
    token = csrf_of(client.get("/model").text)
    response = client.post("/model", data={"provider": "openrouter", "model": "vendor/model", "csrf": token})
    assert response.status_code == 400 and "needs an API key" in response.text
    assert OnboardingStore(root).load().model is None


def test_sources_step_shows_what_could_not_be_read(setup):
    client, root = setup
    token = csrf_of(client.get("/model").text)
    client.post("/model", data={"provider": "offline", "csrf": token})
    response = client.post("/sources", data={"website": "ftp://example.org", "csrf": token})
    assert response.status_code == 400 and "http(s) address" in response.text
    assert OnboardingStore(root).load().website == "ftp://example.org"
    response = client.post(
        "/sources", data={"csrf": token}, files={"documents": ("sheet.xlsx", b"x", "text/plain")}
    )
    assert response.status_code == 400 and "unsupported" in response.text


def test_brand_step_checks_colours_and_keeps_files(setup):
    client, root = setup
    token = csrf_of(client.get("/model").text)
    response = client.post("/brand", data={"action": "save", "colors": "blue", "csrf": token})
    assert response.status_code == 400 and "hex codes" in response.text
    response = client.post(
        "/brand",
        data={"action": "save", "colors": "#123456, #abc", "fonts": "Inter", "csrf": token},
        files={"files": ("guide.md", b"Use the logo on white only.", "text/markdown")},
    )
    assert response.status_code == 303
    brand = OnboardingStore(root).load().brand
    assert brand.provided and brand.colors == ["#123456", "#abc"] and brand.files == ["guide.md"]
    assert "Use the logo on white only." in brand.notes


def test_setup_answers_only_localhost_and_checks_csrf(tmp_path: Path):
    app = create_onboarding_app(tmp_path / "proj")
    assert TestClient(app, base_url="http://attacker.example").get("/model").status_code == 400
    assert TestClient(app, base_url="http://[::1]:8765").get("/model").status_code == 200
    client = TestClient(app, base_url="http://127.0.0.1")
    assert client.post("/model", data={"provider": "offline", "csrf": "forged"}).status_code == 400


def test_cli_onboard_listens_only_on_localhost(tmp_path: Path):
    result = CliRunner().invoke(cli, ["onboard", str(tmp_path), "--host", "0.0.0.0"])  # noqa: S104
    assert result.exit_code == 1
    assert "only listens on localhost" in result.output
