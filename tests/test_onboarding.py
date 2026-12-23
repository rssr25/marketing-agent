from __future__ import annotations

import datetime as dt
import re
import stat
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import yaml

from marketing_agent.config import load_config
from marketing_agent.errors import OnboardingError
from marketing_agent.knowledge import load_knowledge
from marketing_agent.onboarding.agent import (
    CLOSING,
    Onboarder,
    build_onboarding_provider,
    models_to_choose,
    tidy_profile,
    tidy_text,
    tidy_texts,
)
from marketing_agent.onboarding.models import (
    Answer,
    Audience,
    BrandKit,
    CheckedLine,
    FactCheck,
    FAQEntry,
    ModelChoice,
    OnboardingState,
    Organization,
    PlannedChannel,
    PlannedMessage,
    PlannedMoment,
    ProductProfile,
    ProductUsage,
    Question,
    RetentionProgram,
    RetentionStrategy,
    Sourced,
    Theme,
)
from marketing_agent.onboarding.project import create_project, render_project
from marketing_agent.onboarding.sources import SourceText
from marketing_agent.onboarding.store import OnboardingStore, env_values, safe_filename, set_env_values
from marketing_agent.retention import load_retention
from marketing_agent.season import load_season
from tests.onboarding_data import TODAY, make_state

# --------------------------------------------------------------------------- agent


def test_onboarder_drafts_a_profile_works_the_answers_in_and_plans():
    provider = build_onboarding_provider(ModelChoice(provider="offline"), None)
    agent = Onboarder(provider, today=TODAY)
    texts = [
        SourceText("website", "https://example.org/", "Welcome. Join now.", "Example"),
        SourceText("description", "your description", "Calendar for classes. It is free."),
    ]
    profile = agent.draft_profile(texts)
    assert profile.name == "Calendar"
    assert profile.links == {"home": "https://example.org/"}
    sent = provider.calls[0]["context"]["sources"]  # type: ignore[attr-defined]
    assert [s["kind"] for s in sent] == ["description", "website"]
    assert profile.open_questions[-1] == CLOSING  # asked last, whatever the model asks

    goals, dates = profile.open_questions[:2]
    answers = [
        Answer(question_id="note_1", question="A correction", answer="It is for schools.", worked_in=True),
        Answer(question_id=goals.id, question=goals.question, answer="500 classes"),
        Answer(question_id=dates.id, question=dates.question, skipped=True),
    ]
    updated = agent.apply_answers(profile, answers)
    sent = provider.calls[-1]["context"]  # type: ignore[attr-defined]
    assert [a["answer"] for a in sent["earlier_answers"]] == ["It is for schools."]
    assert [(a["answer"], a["skipped"]) for a in sent["new_answers"]] == [("500 classes", False), ("", True)]
    assert updated.open_questions == []
    assert updated.internal == ["500 classes"]

    plan = agent.draft_plan(updated, answers=answers)
    assert plan.headline and plan.phases and plan.channels and plan.moments
    sent = provider.calls[-1]["context"]  # type: ignore[attr-defined]
    assert dates.question in sent["unanswered_questions"]
    assert sent["today"] == "2027-03-02 Tuesday"
    calendar = sent["calendar"]
    assert calendar["first_weekday_of_each_month"]["April 2027"].startswith(
        "Thursday 1, Friday 2, Saturday 3"
    )
    assert "2027-03-07 Sunday: Mother's Day in the United Kingdom and Ireland" in calendar["days_that_move"]
    assert "Write in English." in provider.calls[-1]["system"]  # type: ignore[attr-defined]

    strategy = agent.draft_retention(updated, answers=answers)
    assert strategy.programs and strategy.not_sending
    sent = provider.calls[-1]["context"]  # type: ignore[attr-defined]
    assert sent["profile"]["usage"]["events"] == [{"name": "signed up", "details": "when", "source": ""}]
    assert [a["answer"] for a in sent["interview"]] == ["It is for schools.", "500 classes"]
    assert "previous_strategy" not in sent

    agent.draft_retention(updated, answers=answers, feedback="No emails on Sundays", previous=strategy)
    revised = provider.calls[-1]  # type: ignore[attr-defined]
    assert revised["context"]["feedback_on_previous_strategy"] == "No emails on Sundays"
    assert revised["context"]["previous_strategy"]["programs"][0]["name"] == "First task"
    assert "Revise it accordingly" in revised["system"]


def test_new_questions_come_back_only_as_far_as_they_are_wanted():
    reply = ProductProfile(
        name="X", open_questions=[Question(id=f"q{n}", question=f"{n}?") for n in range(5)]
    )
    asked = [Answer(question_id="q0", question="0?", answer="yes")]
    for wanted, back in ((0, []), (3, ["q1", "q2", "q3"])):
        provider = build_onboarding_provider(ModelChoice(provider="offline"), None)
        provider._queue["onboarding_answers"] = [reply.model_dump_json()]  # type: ignore[attr-defined]
        updated = Onboarder(provider, today=TODAY).apply_answers(ProductProfile(), asked, follow_ups=wanted)
        assert [q.id for q in updated.open_questions] == back


def test_the_last_question_is_the_open_one_in_the_words_of_the_model():
    own = Question(
        id="anything_else", question="Was habe ich nicht gefragt?", why="Schließzeiten.", priority=1
    )
    questions = [own, *(Question(id=f"q{n}", question=f"{n}?") for n in range(9))]
    profile = read_as(ProductProfile(name="X", language="de", goals=["Grow"], open_questions=questions))
    assert [q.id for q in profile.open_questions] == [*(f"q{n}" for n in range(7)), "anything_else"]
    assert profile.open_questions[-1].question == "Was habe ich nicht gefragt?"
    assert profile.language == "German"


def read_as(profile: ProductProfile) -> ProductProfile:
    """What the team makes of a profile that the model returns for some source."""
    provider = build_onboarding_provider(ModelChoice(provider="offline"), None)
    provider._queue["onboarding_profile"] = [profile.model_dump_json()]  # type: ignore[attr-defined]
    return Onboarder(provider, today=TODAY).draft_profile([SourceText("description", "yours", "X.", "")])


def test_what_every_plan_needs_is_asked_first():
    own = [Question(id=i, question=f"{i}?", priority=1) for i in ("colour", "dates", "goal", "size")]
    profile = read_as(ProductProfile(name="X", open_questions=own))
    assert [q.id for q in profile.open_questions] == ["goal", "dates", "colour", "size", "anything_else"]


def test_the_goal_is_asked_for_unless_it_is_known():
    """Without it nobody can say whether the plan works, so it does not depend on the model."""
    asked = [q.id for q in read_as(ProductProfile(name="X")).open_questions]
    assert asked == ["goal", "anything_else"]
    asked = [q.id for q in read_as(ProductProfile(name="X", goals=["300 orders a month"])).open_questions]
    assert asked == ["anything_else"]


def test_texts_are_in_the_language_of_the_team_when_nobody_named_one():
    assert read_as(ProductProfile(name="X", language="French")).languages == ["fr"]
    assert read_as(ProductProfile(name="X", language="French", languages=["en"])).languages == ["en"]
    assert read_as(ProductProfile(name="X", language="Klingon")).languages == ["en"]


def second_look(*lines: CheckedLine) -> Onboarder:
    provider = build_onboarding_provider(ModelChoice(provider="offline"), None)
    provider._queue["onboarding_facts"] = [FactCheck(lines=list(lines)).model_dump_json()]  # type: ignore[attr-defined]
    return Onboarder(provider, today=TODAY)


def test_the_second_look_is_shown_the_numbers_only_the_team_may_know():
    state = make_state()
    assert state.plan is not None and state.profile is not None
    state.profile.goals = ["1,800 new classes by December"]
    state.profile.facts.append(Sourced(text="24 doors, 300 puzzles", source="website"))
    plan = state.plan.model_copy(deep=True)
    plan.moments = []
    plan.themes = [
        Theme(name="Together", first_line="1.800 classes, and yours is one of them."),
        Theme(name="Puzzles", first_line="300 puzzles are waiting."),
    ]
    agent = second_look()
    agent.put_right(plan, state.profile, state.answers)
    [call] = agent.provider.calls  # type: ignore[attr-defined]
    lines = call["context"]["lines"]
    assert [line.get("only_the_team_may_know") for line in lines] == [["1.800"], None]


def test_the_second_look_takes_out_what_nobody_said():
    state = make_state()
    assert state.plan is not None and state.retention is not None and state.profile is not None
    plan = state.plan.model_copy(deep=True)
    plan.themes = [
        Theme(name="Voices", first_line="Marie solved 24 doors in one day."),
        Theme(name="Questions"),  # nothing to read yet
    ]
    agent = second_look(
        CheckedLine(
            id="line_1", says="Marie solved 24 doors", instead="How long does one door take? (website)"
        ),
        CheckedLine(id="line_2", says="nothing new"),
        CheckedLine(id="line_99", says="a line nobody sent", instead="Buy now"),
    )
    checked = agent.put_right(plan, state.profile, state.answers)
    assert checked.themes[0].first_line == "How long does one door take?"
    assert checked.moments == plan.moments and checked.strategy == plan.strategy
    assert plan.themes[0].first_line == "Marie solved 24 doors in one day."  # the draft stays as it was

    call = agent.provider.calls[0]["context"]  # type: ignore[attr-defined]
    assert call["known"]["profile"]["name"] == "KI Calendar"
    first, second = call["lines"][:2]
    assert (first["text"], first["use"]) == (
        "Marie solved 24 doors in one day.",
        "the first line of a post on “Voices”",
    )
    assert second["when"] == f"{plan.moments[0].date} {plan.moments[0].date:%A}, {plan.moments[0].time}"


def test_the_second_look_reads_what_the_product_will_say_for_months():
    state = make_state()
    assert state.retention is not None and state.profile is not None
    agent = second_look(CheckedLine(id="line_1", says="20% off", instead="Your next door is open."))
    checked = agent.put_right(state.retention, state.profile, state.answers)
    says = [message.says for program in checked.programs for message in program.messages]
    assert says == ["Your next door is open.", "How far the class got this week"]
    (first, second) = agent.provider.calls[0]["context"]["lines"]  # type: ignore[attr-defined]
    assert (first["when"], second["when"]) == ("one day before a door closes", "Friday")
    assert first["use"] == "a message of the program “Door still open”"

    nothing = second_look()
    assert nothing.put_right(RetentionStrategy(), state.profile, []) == RetentionStrategy()
    assert not nothing.provider.calls  # type: ignore[attr-defined]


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


@pytest.mark.parametrize(
    ("read", "kept"),
    [("Kassel", ""), ("22 Pottery Lane, Bristol BS1 4XX", "22 Pottery Lane, Bristol BS1 4XX")],
)
def test_a_town_is_no_postal_address(read: str, kept: str):
    profile = ProductProfile(organization=Organization(address=read))
    assert tidy_profile(profile).organization.address == kept


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("Free for schools (website https://x.example/about).", "Free for schools."),
        ("No cookies (source: document facts.md); no banner", "No cookies; no banner"),
        ("Runs in the EU (repository docs/hosting.md (section 2))", "Runs in the EU"),
        ("It retries payments (usage.sends_already).", "It retries payments."),
        ("Eight places in every course (interview).", "Eight places in every course."),
        ("Made by hand (Description, website)", "Made by hand"),
        ("In the browser (website or app)", "In the browser (website or app)"),
        ("Works offline (with a paid plan)", "Works offline (with a paid plan)"),
        ("Our website (example.org) has it", "Our website (example.org) has it"),
        ("Built by the lab (interview partners welcome)", "Built by the lab (interview partners welcome)"),
    ],
)
def test_texts_do_not_say_where_they_were_read(written: str, read: str):
    assert tidy_text(written) == read


def test_sources_leave_every_text_that_people_read():
    note = " (website https://x.example/)"
    profile = tidy_profile(
        ProductProfile(
            one_liner=f"A lamp{note}",
            claims=[f"Bright{note}"],
            goals=[f"Sell more{note}"],
            journey=f"They ride home{note}",
            data_available=[f"Orders{note}"],
            usage=ProductUsage(value=f"Being seen{note}", channels=[f"Email{note}"]),
            audiences=[
                Audience(key="all", name="All", message=f"See and be seen{note}", reach=[f"Clubs{note}"])
            ],
            faq=[FAQEntry(question="Loud?", answer=f"No{note}")],
            facts=[Sourced(text=f"It weighs 40 g{note}", source="website https://x.example/")],
            open_questions=[Question(id="price", question=f"What does it cost{note}?")],
        )
    )
    assert "(website" not in profile.model_dump_json()
    assert profile.facts[0].source == "website https://x.example/"  # kept where it is asked for
    nested = {"strategy": f"First schools{note}", "phases": [{"why": f"They plan early{note}", "n": 2}]}
    assert tidy_texts(nested) == {"strategy": "First schools", "phases": [{"why": "They plan early", "n": 2}]}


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


def test_someone_without_a_model_in_mind_sees_what_there_is(respx_mock):
    respx_mock.get("https://openrouter.ai/api/v1/models").respond(
        json={
            "data": [
                {"id": "vendor/writer", "architecture": {"output_modalities": ["text"]}},
                {"id": "vendor/writer:batch", "architecture": {"output_modalities": ["text"]}},
                {"id": "vendor/painter", "architecture": {"output_modalities": ["image"]}},
            ]
        }
    )
    assert models_to_choose(ModelChoice(provider="openrouter"), "key") == ["vendor/writer"]


# --------------------------------------------------------------------------- the interview's state


def test_the_state_says_what_the_person_and_the_team_do_next():
    state = OnboardingState()
    assert (state.step(), state.todo()) == ("product", None)
    state.description = "A lamp for bikes."
    assert (state.step(), state.todo()) == ("model", None)
    state.model = ModelChoice(provider="offline")
    assert (state.step(), state.todo()) == ("product", "read")

    done = make_state()
    state.profile = done.profile
    assert (state.step(), state.todo()) == ("questions", None)
    state.interview_done = True
    assert (state.step(), state.todo()) == ("look", "plan")  # the plan is drafted while the look is chosen
    state.answers = [Answer(question_id="q", question="Q?", answer="Yes.")]
    assert state.todo() == "answers"
    state.answers[0].worked_in = True
    state.brand.provided = False
    assert (state.step(), state.todo()) == ("plan", "plan")
    state.plan = done.plan
    assert (state.step(), state.todo()) == ("plan", "retention")
    state.retention = done.retention
    assert (state.step(), state.todo()) == ("plan", None)
    state.plan_agreed = True
    assert state.step() == "keep"
    state.retention_agreed = True
    assert state.step() == "start"
    state.plan_wish = "Less in summer"
    assert state.todo() == "plan"
    state.read_again = True
    assert (state.step(), state.todo()) == ("product", "read")


def test_skipped_questions_need_no_work_and_are_not_asked_again():
    state = OnboardingState(
        model=ModelChoice(provider="offline"),
        profile=ProductProfile(
            open_questions=[Question(id="a", question="A?"), Question(id="b", question="B?")]
        ),
        answers=[Answer(question_id="a", question="A?", skipped=True)],
        interview_done=True,
    )
    assert [q.id for q in state.to_ask()] == ["b"]
    assert state.todo() == "plan"


def test_an_interview_begun_with_an_earlier_version_goes_on():
    old = make_state().model_dump(mode="json")
    old.update(version=1, answers=[{"question_id": "a", "question": "A?", "answer": "Yes."}])
    for name in ("understood", "rounds", "plan_agreed", "retention_agreed", "plan_wish"):
        del old[name]
    state = OnboardingState.model_validate(old)
    assert (state.version, state.understood, state.rounds) == (2, True, 1)
    assert state.answers[0].worked_in and state.todo() is None
    assert state.step() == "start"


# --------------------------------------------------------------------------- project files


def test_what_was_left_out_of_the_plan_is_said_in_plain_words(tmp_path: Path):
    draft = render_project(make_state(), OnboardingStore(tmp_path), today=TODAY)
    assert draft.notes == [
        "Newsletter does not write to Students: some of them are under 16. The adults around them pass it "
        "on. If only adults can sign up for it, say so under Questions.",
        "Newsletter was also meant for \u201cghosts\u201d, an audience I do not know. I left it out.",
        "\u201cbuild\u201d names \u201ctiktok\u201d, which is none of the plan's channels. I left that out.",
        "\u201cbuild\u201d plans \u201cpodcast\u201d, which your team cannot make. I left it out.",
        "\u201cbuild\u201d and \u201cannounce\u201d overlap. Until the first one ends, only that one counts.",
        "\u201cbroken\u201d ends before it starts. I left it out.",
        "\u201cLate\u201d (1 October): \u201c7.30\u201d is not a time of day. I set 09:00.",
        "\u201cLate\u201d (1 October) points to \u201cnowhere\u201d, which is none of your pages. It goes "
        "without a link.",
        "\u201cStudents | streak\u201d would reach Students by push notification, and some of them are under "
        "16. I left it out.",
        "\u201cLost\u201d is for \u201cghosts\u201d, an audience I do not know. I left it out.",
        "\u201cDoor still open\u201d points to \u201cleaderboard\u201d, which is none of your pages. Its "
        "message has no button yet.",
        "\u201cSilent\u201d has no message. I left it out.",
    ]


def test_checklist_puts_high_impact_first_and_done_last(tmp_path: Path):
    state = make_state()
    assert state.plan is not None
    state.plan.channels.append(PlannedChannel(name="linkedin", kind="social", network="linkedin"))
    draft = render_project(state, OnboardingStore(tmp_path), today=TODAY)
    items = {i.what: i for i in draft.checklist}
    assert draft.checklist[-1].what == "A language model" and draft.checklist[-1].done
    open_impacts = [i.impact for i in draft.checklist if not i.done]
    assert open_impacts == sorted(open_impacts, key=["high", "medium", "low"].index)
    assert {
        "Access to your accounts on Instagram and LinkedIn",
        "Pictures for Instagram",
        "An email service for \u201cNewsletter\u201d",
        "The addresses of everyone who agreed to get \u201cNewsletter\u201d",
        "The link in your Instagram profile: https://calendar.example/?utm_source=instagram&utm_medium=social"
        "&utm_campaign=ki-calendar",
        "Legal details for the foot of every email: legal notice (imprint) page, contact email, postal "
        "address",
        "Who says OK, and on which days",
        "Sign-ups per day, with the tags of the links they came from",
        "A way for your product to take approved messages",
        "Photos of classes",
        "People to write to: press",
    } <= set(items)

    progress = items["Your product sends \u201cClass progress\u201d (email from your product)"]
    assert progress.impact == "high"
    assert progress.why == (
        "It needs to know: Door completed, class finished (it does not record class finished yet). It leaves "
        "out 10% of the people to compare against, and reports for both groups: share of classes that "
        "complete door 24. It may send this because of: opt-in at registration. See docs/retention.md."
    )
    door = items["Your product sends \u201cDoor still open\u201d (message inside your product)"]
    assert door.impact == "medium" and "Without people left out to compare against" in door.why
    assert "It fills in door_number for each person." in door.why
    assert "The message has no button yet" in door.why and door.page == "keep"  # its link was unknown
    assert not any("streak" in what or "Lost" in what for what in items)
    assert "- [x] **A language model**" in draft.files["NEXT-STEPS.md"]


def test_the_project_answers_at_the_address_the_interview_had(tmp_path: Path):
    store = OnboardingStore(tmp_path / "proj")
    create_project(make_state(), store, today=TODAY, base_url="http://localhost:9000")
    assert yaml.safe_load((store.root / "config.yaml").read_text())["project"]["public_base_url"] == (
        "http://localhost:9000"
    )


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
    lists = cfg.channels["newsletter"].audiences
    assert {key: a.description for key, a in lists.items()} == {
        "subscribers": "Everyone who signed up for Newsletter: Teachers"
    }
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
        "subscribers",
        dt.time(7, 30),
        "The start everyone waits for",
    )
    assert [m.id for m in season.moments] == ["late", "mail-only", "door-1"]

    kb = load_knowledge(cfg.knowledge_dir)
    assert kb.facts.facts == ["Taking part is free."]
    assert kb.facts.organization.imprint_url is None
    assert kb.facts.dates == {"door_1": date(2027, 12, 1)}
    assert set(kb.docs) == {"product", "audiences"}
    assert "never by marketing email" in kb.docs["audiences"]
    assert set(kb.internal) == {"business", "strategy", "retention"}
    business = kb.internal["business"]
    assert "- How often they come back: daily in December" in business
    assert "- door completed: which door, when" in business
    assert "- password reset (email)" in business
    retention = kb.internal["retention"]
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


def test_what_only_the_team_may_know_stays_out_of_every_public_text(tmp_path: Path):
    state = make_state()
    assert state.profile is not None and state.plan is not None
    state.profile.goals = ["Fill the empty places"]
    state.profile.internal = ["Three of ten places stay empty"]
    state.profile.usage.drop_off = "Most give up in week two"
    state.profile.approvals = "Kim, on Mondays"
    state.profile.audiences[0].notes = "They complain about the price"
    state.plan.themes = [Theme(name="Behind the doors", why="People like to look", first_line="Guess who:")]
    draft = render_project(state, OnboardingStore(tmp_path), today=TODAY)
    said = "Fill the empty places|Three of ten places|Most give up|Kim, on Mondays|complain about the price"
    holds = {name for name, text in draft.files.items() if re.search(said, text)}
    assert holds == {"knowledge/internal/business.md", "NEXT-STEPS.md"}  # the checklist names who says OK
    assert "You said: Kim, on Mondays." in draft.files["NEXT-STEPS.md"]
    strategy = draft.files["knowledge/internal/strategy.md"]
    assert "- Behind the doors. People like to look. It could begin: \u201cGuess who:\u201d" in strategy


def test_a_team_with_several_lists_keeps_them_apart(tmp_path: Path):
    state = make_state()
    assert state.profile is not None and state.plan is not None
    state.profile.audiences.append(Audience(key="parents", name="Parents"))
    newsletter = state.plan.channels[1]
    newsletter.audiences, newsletter.separate_lists = ["teachers", "parents", "students"], True
    state.plan.moments = state.plan.moments[:2]
    state.plan.moments[1].audience = "parents"
    draft = render_project(state, OnboardingStore(tmp_path), today=TODAY)
    lists = yaml.safe_load(draft.files["config.yaml"])["channels"]["newsletter"]["audiences"]
    assert list(lists) == ["teachers", "parents"]
    needed = {i.what for i in draft.checklist}
    assert "The addresses of Parents who agreed to get \u201cNewsletter\u201d" in needed
    moments = {m["id"]: m for m in yaml.safe_load(draft.files["season.yaml"])["moments"]}
    assert moments["mail-only"]["audience"] == "parents"
    assert moments["door-1"]["channels"] == ["instagram"]  # nobody said whose list
    assert any("does not go out by Newsletter: it names no audience there" in note for note in draft.notes)


def test_a_mailing_list_keeps_the_rhythm_its_readers_signed_up_for(tmp_path: Path):
    state = make_state()
    assert state.plan is not None
    state.plan.channels[1].days_apart = 28
    days = {"first": date(2027, 9, 4), "same-day": date(2027, 9, 4), "soon": date(2027, 9, 18)}
    state.plan.moments = [  # a month later, but for a day
        PlannedMoment(id=key, date=day, title=key, channels=["Instagram", "newsletter"])
        for key, day in {**days, "month-later": date(2027, 10, 1)}.items()
    ]
    draft = render_project(state, OnboardingStore(tmp_path), today=TODAY)
    policy = yaml.safe_load(draft.files["config.yaml"])["policy"]
    assert {"channel": "newsletter", "kind": "email_campaign", "max_items": 1, "per_days": 28} in policy[
        "caps"
    ]
    assert policy["audience_cooldown_days"] == 28
    moments = yaml.safe_load(draft.files["season.yaml"])["moments"]
    assert [m["id"] for m in moments if "newsletter" in m["channels"]] == ["first", "month-later"]
    assert [m["id"] for m in moments if "instagram" in m["channels"]] == [*days, "month-later"]
    assert (
        "\u201csoon\u201d (18 September) does not go out by Newsletter: \u201cfirst\u201d does, 14 days "
        "earlier, and people there get at most one email a month."
    ) in draft.notes
    assert "Cadence: at most one email a month" in draft.files["knowledge/internal/strategy.md"]


@pytest.mark.parametrize(
    ("most", "left"),
    [
        (None, {"social_post": 6, "email_campaign": 1, "outreach": 5}),
        (12, {"social_post": 6, "email_campaign": 1, "outreach": 5}),
        (5, {"social_post": 3, "email_campaign": 1, "outreach": 1}),
        (2, {"social_post": 1, "email_campaign": 1}),
        (1, {"social_post": 1}),
    ],
)
def test_the_plan_asks_for_no_more_than_the_team_can_read(tmp_path: Path, most, left):
    state = make_state()
    assert state.plan is not None
    state.plan.messages_a_week = most
    state.plan.phases = state.plan.phases[:1]
    state.plan.phases[0].weekly_budget = {"social_post": 6, "email_campaign": 1, "outreach": 5}
    draft = render_project(state, OnboardingStore(tmp_path), today=TODAY)
    [phase] = yaml.safe_load(draft.files["season.yaml"])["phases"]
    assert phase["weekly_budget"] == left
    cut = f"asked for 12 messages a week. I cut it to {most}: one of you reads every message."
    assert any(cut in note for note in draft.notes) == (sum(left.values()) < 12)


def test_what_everyone_gets_on_the_same_day_is_not_the_products_job(tmp_path: Path):
    state = make_state()
    assert state.retention is not None
    messages = [PlannedMessage(when="the day before the opening", says="Doors open at nine.")]
    everyone: dict[str, Any] = {"audience": "teachers", "messages": messages}
    state.retention.programs = [
        RetentionProgram(name="Tomorrow we open", channel="email", **everyone),
        RetentionProgram(
            name="In the app", channel="in_app", **everyone
        ),  # nothing but the product gets there
    ]
    draft = render_project(state, OnboardingStore(tmp_path), today=TODAY)
    programs = yaml.safe_load(draft.files["retention.yaml"])["programs"]
    assert [program["name"] for program in programs] == ["In the app"]
    assert any("Tomorrow we open" in note and "an email for the plan" in note for note in draft.notes)


def test_a_list_of_children_is_no_list(tmp_path: Path):
    state = make_state()
    assert state.plan is not None
    state.plan.channels[1].audiences = ["students"]
    draft = render_project(state, OnboardingStore(tmp_path), today=TODAY)
    assert yaml.safe_load(draft.files["config.yaml"])["channels"]["newsletter"]["audiences"] == {}
    assert "Newsletter has nobody it may write to yet." in draft.notes


def test_where_the_team_cannot_post_a_person_does(tmp_path: Path):
    state = make_state()
    assert state.plan is not None
    state.plan.channels.append(PlannedChannel(name="github", kind="social", network="GitHub"))
    store = OnboardingStore(tmp_path / "proj")
    create_project(state, store, today=TODAY)
    env = {"MA_SECRET_KEY": "x" * 32, "OPENROUTER_API_KEY": "k"}
    cfg = load_config(store.root / "config.yaml", env=env)
    assert cfg.policy.channel_autonomy == {"github": "draft_only"}
    draft = render_project(state, store, today=TODAY)
    needed = {i.what for i in draft.checklist}
    assert "Someone who posts on GitHub" in needed and "Access to your account on Instagram" in needed
    assert "a person puts it up by hand" in draft.files["knowledge/internal/strategy.md"]


def test_what_the_person_filled_in_wins_over_what_was_read(tmp_path: Path):
    state = make_state()
    assert state.profile is not None
    state.sender = {
        "name": "Lab Ltd",
        "address": "1 High Street\nExampletown 12345",
        "contact_email": "",
        "privacy_url": "",
        "imprint_url": "https://calendar.example/imprint",
    }
    state.links = {"door": "https://calendar.example/doors"}
    facts = yaml.safe_load(
        render_project(state, OnboardingStore(tmp_path), today=TODAY).files["knowledge/facts.yaml"]
    )
    assert facts["organization"] == {
        "name": "Lab Ltd",
        "imprint_url": "https://calendar.example/imprint",
        "privacy_url": None,  # it was read somewhere, and taken out
        "contact_email": None,
        "address": "1 High Street\nExampletown 12345",
    }
    assert facts["links"]["door"] == "https://calendar.example/doors"
    assert state.profile.organization.name == "Lab"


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
