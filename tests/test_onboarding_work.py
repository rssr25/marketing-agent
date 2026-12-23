"""The team's share of the interview, done in the background."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from marketing_agent.config import LLMProviderConfig
from marketing_agent.errors import LLMError, OnboardingError, ReplyCutOff
from marketing_agent.llm.fake import FakeProvider
from marketing_agent.onboarding.agent import Onboarder
from marketing_agent.onboarding.models import (
    Answer,
    BrandKit,
    ModelChoice,
    OnboardingState,
    ProductProfile,
    Question,
)
from marketing_agent.onboarding.store import OnboardingStore
from marketing_agent.onboarding.work import Worker, explain
from tests.onboarding_data import TODAY, make_state

LONG = 10.0  # seconds; what is waited for takes milliseconds


class Team:
    """A worker on a folder, with a model that can be held up or made to fail."""

    def __init__(self, root: Path, state: OnboardingState) -> None:
        self.store = OnboardingStore(root)
        self.store.save(state)
        self.provider = FakeProvider("fake", LLMProviderConfig(type="fake"))
        self.ask = self.provider.complete
        self.provider.complete = self._complete  # type: ignore[method-assign]
        self.before: Callable[[str], None] = lambda role: None
        self.worker = Worker(self.store, lambda state: Onboarder(self.provider, today=TODAY))

    def _complete(self, **request: Any) -> Any:
        self.before(request["system"].split("\n", 1)[0].removeprefix("ROLE: onboarding_"))
        return self.ask(**request)

    @property
    def state(self) -> OnboardingState:
        return self.store.load()

    @property
    def asked(self) -> list[str]:
        return [call["role"].removeprefix("onboarding_") for call in self.provider.calls]


@pytest.fixture
def team(tmp_path: Path) -> Callable[[OnboardingState], Team]:
    return lambda state: Team(tmp_path / "proj", state)


def interviewed(**changes: Any) -> OnboardingState:
    """The interview is over, and nothing is planned yet."""
    state = make_state().model_copy(update={"plan": None, "retention": None, **changes})
    state.model = ModelChoice(provider="offline")
    return state


def test_it_reads_the_sources_and_then_waits_for_the_person(team):
    t = team(OnboardingState(model=ModelChoice(provider="offline"), description="Lantern is a bike light."))
    t.worker.go_on(patience=LONG)
    state = t.state
    assert state.profile is not None and state.profile.name == "Lantern"
    assert [s.ref for s in state.sources] == ["your description"]
    assert t.asked == ["profile"] and state.step() == "questions"
    assert t.worker.now is None and t.worker.problem is None
    assert "read" in state.took


def test_it_works_answers_in_and_drafts_both_plans_while_the_person_goes_on(team):
    t = team(interviewed(answers=[Answer(question_id="q", question="How many?", answer="500")]))
    t.worker.go_on(patience=LONG)
    state = t.state
    assert t.asked == ["answers", "plan", "facts", "retention", "facts"]
    assert state.answers[0].worked_in and state.rounds == 1
    assert state.plan and state.retention and state.todo() is None


def test_answers_may_raise_questions_once(team):
    t = team(interviewed(answers=[Answer(question_id="q", question="How many?", answer="500")]))
    more = ProductProfile(name="X", open_questions=[Question(id="when", question="By when?")])
    t.provider._queue["onboarding_answers"] = [more.model_dump_json()] * 2
    t.worker.go_on(patience=LONG)
    assert not t.state.interview_done and t.state.step() == "questions"
    assert t.asked == ["answers"]  # no plan before the person has answered

    with t.worker.change() as state:
        state.answers.append(Answer(question_id="when", question="By when?", answer="May"))
        state.interview_done = True
    t.worker.go_on(patience=LONG)
    assert t.state.interview_done and t.state.to_ask() == []
    assert t.asked == ["answers", "answers", "plan", "facts", "retention", "facts"]


def test_enough_means_no_more_questions(team):
    t = team(interviewed(enough=True, answers=[Answer(question_id="q", question="How many?", answer="500")]))
    more = ProductProfile(name="X", open_questions=[Question(id="when", question="By when?")])
    t.provider._queue["onboarding_answers"] = [more.model_dump_json()]
    t.worker.go_on(patience=LONG)
    assert t.state.to_ask() == [] and t.state.plan is not None


def test_the_newest_word_on_who_sends_the_emails_counts(team):
    state = interviewed(answers=[Answer(question_id="note_1", question="?", answer="We moved")])
    state.sender = {"name": "Lab Ltd", "address": "", "contact_email": "old@example.org", "privacy_url": ""}
    t = team(state)
    updated = state.profile.model_copy(deep=True)
    updated.organization.address = "2 New Street, Exampletown 12345"  # told in the answer
    t.provider._queue["onboarding_answers"] = [updated.model_dump_json()]
    t.worker.go_on(patience=LONG)
    assert t.state.sender == {**state.sender, "address": "2 New Street, Exampletown 12345"}
    known = t.state.known().organization
    assert (known.name, known.address) == ("Lab Ltd", "2 New Street, Exampletown 12345")
    assert known.privacy_url == ""  # taken out in the form, and nobody named another


def test_a_wish_changes_the_plan_it_was_made_for(team):
    state = make_state()
    state.model, state.plan_wish = ModelChoice(provider="offline"), "Nothing in summer"
    t = team(state)
    t.worker.go_on(patience=LONG)
    assert t.asked == ["plan", "facts"]
    sent = t.provider.calls[0]["context"]
    assert sent["feedback_on_previous_plan"] == "Nothing in summer"
    assert sent["previous_plan"]["strategy"] == state.plan.strategy  # type: ignore[union-attr]
    assert (t.state.plan_wish, t.state.plan_feedback) == ("", ["Nothing in summer"])


def test_what_changed_meanwhile_is_not_overwritten(team):
    t = team(interviewed())
    drafting, go = threading.Event(), threading.Event()

    def hold(role: str) -> None:
        if role == "plan" and not drafting.is_set():
            drafting.set()
            assert go.wait(LONG)

    t.before = hold
    t.worker.go_on()
    assert drafting.wait(LONG)
    now = t.worker.now
    assert now is not None and now.job == "plan"
    with t.worker.change() as state:  # another page is saved while the plan is drafted ...
        state.brand = BrandKit(provided=True, colors=["#123456"])
    with t.worker.change() as state:  # ... and the person corrects something the plan rests on
        state.answers.append(Answer(question_id="note_1", question="More", answer="We moved."))
    go.set()
    t.worker.go_on(patience=LONG)
    assert t.asked == [
        "plan",
        "facts",
        "answers",
        "plan",
        "facts",
        "retention",
        "facts",
    ]  # the first is dropped
    assert t.state.brand.colors == ["#123456"] and t.state.answers[0].worked_in


def test_a_failure_is_explained_and_the_next_try_goes_on(team):
    t = team(interviewed())

    def refuse(role: str) -> None:
        raise LLMError("fake: HTTP 401", status=401)

    t.before = refuse
    t.worker.go_on(patience=LONG)
    problem = t.worker.problem
    assert problem is not None and problem.job == "plan" and problem.blames_model
    assert "does not accept the key" in problem.message
    assert t.worker.now is None and t.state.plan is None

    t.before = lambda role: None
    t.worker.go_on(patience=LONG)
    assert t.worker.problem is None and t.state.retention is not None


def test_a_bug_is_said_and_logged(team, caplog: pytest.LogCaptureFixture):
    t = team(interviewed())

    def break_down(role: str) -> None:
        raise ZeroDivisionError("oops")

    t.before = break_down
    with caplog.at_level(logging.ERROR):
        t.worker.go_on(patience=LONG)
    assert t.worker.problem is not None and not t.worker.problem.blames_model
    assert "ZeroDivisionError: oops" in t.worker.problem.message
    assert "onboarding: plan failed" in caplog.text


def test_nothing_starts_before_someone_says_so(team):
    t = team(interviewed())
    again = Worker(t.store, lambda state: Onboarder(t.provider, today=TODAY))  # the program was restarted
    assert again.now is None and again.seconds() == 0 and t.asked == []
    again.go_on(patience=LONG)
    assert t.state.plan is not None


def test_reading_again_starts_the_interview_over_but_keeps_the_look(team):
    state = make_state()
    state.model, state.description, state.read_again = (
        ModelChoice(provider="offline"),
        "Lantern shines.",
        True,
    )
    state.brand = BrandKit(provided=True, colors=["#123456"])
    state.understood = state.plan_agreed = True
    t = team(state)
    t.worker.go_on(patience=LONG)
    after = t.state
    assert after.profile is not None and after.profile.name == "Lantern"
    assert after.plan is None and after.retention is None and not after.understood
    assert not (after.plan_agreed or after.interview_done or after.read_again or after.answers)
    assert after.brand.colors == ["#123456"]


def test_a_change_that_fails_leaves_the_state_as_it_was(team):
    t = team(OnboardingState(description="before"))
    with pytest.raises(OnboardingError), t.worker.change() as state:
        state.description = "after"
        raise OnboardingError("no")
    assert t.state.description == "before"


def test_a_missing_document_and_no_other_source_is_a_problem(team):
    t = team(OnboardingState(model=ModelChoice(provider="offline"), documents=["gone.pdf"]))
    t.worker.go_on(patience=LONG)
    assert t.worker.problem is not None and "describe the product" in t.worker.problem.message
    assert not t.worker.problem.blames_model


def test_a_reply_that_was_cut_off_says_what_to_change():
    said = explain(ReplyCutOff("onboarding: the reply was cut off at the limit of 24000 tokens"))
    assert "limit of 24000 tokens. Raise 'Longest reply'" in said and "everything is kept" in said
