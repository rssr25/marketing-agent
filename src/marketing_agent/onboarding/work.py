"""The team's share of the interview, done in the background while the person goes on.

What there is to do follows from the stored state (:meth:`OnboardingState.todo`): read the sources, work the
answers in, draft the plan, draft the retention strategy. One thing at a time, each with a long call to the
model, and a second one that checks the two drafts. Nothing starts on its own, only after the person sent
something (:meth:`Worker.go_on`), and nothing is lost when the program stops: what was not finished is still
to do.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

from marketing_agent.errors import LLMError, MarketingAgentError, OnboardingError, ReplyCutOff
from marketing_agent.llm import plain_error
from marketing_agent.onboarding.agent import MAX_FOLLOW_UPS, Onboarder
from marketing_agent.onboarding.models import (
    ROUNDS,
    FoundLook,
    Job,
    MarketingPlan,
    OnboardingState,
    RetentionStrategy,
    SourceRecord,
)
from marketing_agent.onboarding.sources import (
    ReadResult,
    SourceText,
    Tell,
    read_document,
    read_repository,
    read_website,
)
from marketing_agent.onboarding.store import OnboardingStore

log = logging.getLogger(__name__)

# What a result rests on. If the person changes any of it meanwhile, the result is dropped and the work starts
# over from the new state.
_BASIS: dict[Job, tuple[str, ...]] = {
    "read": ("description", "website", "repository", "documents"),
    "answers": ("profile", "answers", "enough"),
    "plan": ("profile", "answers", "plan", "plan_wish"),
    "retention": ("profile", "answers", "retention", "retention_wish"),
}

CHECKING = "Checking that it promises nothing you did not tell me"

Apply = Callable[[OnboardingState], None]


@dataclass
class Progress:
    """What the team is doing right now."""

    job: Job
    started: float
    lines: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Problem:
    """Why the team could not go on."""

    job: Job
    message: str
    blames_model: bool = False  # choosing another model, or changing its settings, may help


def explain(exc: Exception) -> str:
    """The error in words that say what to do."""
    if isinstance(exc, ReplyCutOff):
        return f"{exc}. Raise 'Longest reply' on the language model's page and try again; everything is kept"
    if isinstance(exc, LLMError):
        return plain_error(exc)
    if isinstance(exc, MarketingAgentError):
        return str(exc)
    return f"something in this program broke ({exc.__class__.__name__}: {exc}); its log says more"


class Worker:
    def __init__(
        self,
        store: OnboardingStore,
        onboarder: Callable[[OnboardingState], Onboarder],
        *,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.now: Progress | None = None
        self.problem: Problem | None = None
        self._onboarder = onboarder
        self._http = http_client
        self._clock = clock
        self._lock = threading.RLock()  # held while the stored state is read, changed and written
        self._idle = threading.Event()
        self._idle.set()
        self._jobs: dict[Job, Callable[[OnboardingState, Tell], Apply]] = {
            "read": self._read,
            "answers": self._answers,
            "plan": self._plan,
            "retention": self._retention,
        }

    @contextmanager
    def change(self) -> Iterator[OnboardingState]:
        """Read the state, change it, store it: a page and the work in the background never overwrite each
        other. If the block raises, nothing is stored."""
        with self._lock:
            state = self.store.load()
            yield state
            self.store.save(state)

    def go_on(self, *, patience: float = 0.0) -> None:
        """Do what there is to do, and wait for it for at most ``patience`` seconds."""
        with self._lock:
            self.problem = None
            if self.now is None and (job := self.store.load().todo()):
                self._idle.clear()
                self.now = Progress(job, self._clock())
                threading.Thread(target=self._work, name="onboarding", daemon=True).start()
        self._idle.wait(patience)

    def seconds(self) -> int:
        """How long the current work has taken so far."""
        now = self.now
        return int(self._clock() - now.started) if now else 0

    # ------------------------------------------------------------------ in the background

    def _next(self) -> OnboardingState | None:
        with self._lock:
            state = self.store.load()
            job = state.todo()
            if job is None:
                self._rest()
                return None
            self.now = Progress(job, self._clock())
            return state

    def _rest(self, problem: Problem | None = None) -> None:
        """Nothing left to do, or no way on. All of it under the lock, so the next go_on() starts anew."""
        with self._lock:
            self.now, self.problem = None, problem
            self._idle.set()

    def _work(self) -> None:
        job: Job = "read"
        try:
            while (state := self._next()) is not None and (now := self.now) is not None:
                job = now.job
                basis = _basis(state, job)
                apply = self._jobs[job](state, now.lines.append)
                with self.change() as latest:
                    if _basis(latest, job) == basis:
                        apply(latest)
        except Exception as exc:
            if not isinstance(exc, MarketingAgentError):
                log.exception("onboarding: %s failed", job)
            self._rest(Problem(job, explain(exc), isinstance(exc, LLMError)))

    def _timed(self, ask: Callable[[], Any]) -> tuple[Any, float]:
        started = self._clock()
        return ask(), self._clock() - started

    def _read(self, state: OnboardingState, tell: Tell) -> Apply:
        read = read_sources(state, self.store, self._http, tell)
        tell("Thinking about what it says")
        profile, took = self._timed(lambda: self._onboarder(state).draft_profile(read.texts))

        def apply(latest: OnboardingState) -> None:
            self.store.save_sources(read.texts)
            latest.sources = [
                SourceRecord(kind=t.kind, ref=t.ref, title=t.title, chars=len(t.text)) for t in read.texts
            ]
            latest.skipped, latest.found = read.skipped, read.look
            latest.profile, latest.read_again = profile, False
            # A new profile starts the interview over; the look and the model stay.
            fresh = OnboardingState()
            for name in _INTERVIEW:
                setattr(latest, name, getattr(fresh, name))
            latest.took["read"] = took

        return apply

    def _answers(self, state: OnboardingState, tell: Tell) -> Apply:
        assert state.profile is not None
        profile = state.profile
        last_round = state.enough or state.rounds + 1 >= ROUNDS
        updated, took = self._timed(
            lambda: self._onboarder(state).apply_answers(
                profile, state.answers, follow_ups=0 if last_round else MAX_FOLLOW_UPS
            )
        )

        def apply(latest: OnboardingState) -> None:
            before, after = profile.organization.model_dump(), updated.organization.model_dump()
            for name in latest.sender:  # what they say now wins over what they put into the form before
                if after[name] and after[name] != before[name]:
                    latest.sender[name] = after[name]
            latest.profile = updated
            for answer in latest.answers:
                answer.worked_in = True
            latest.rounds += 1
            latest.interview_done = not latest.to_ask()
            latest.took["answers"] = took

        return apply

    def _plan(self, state: OnboardingState, tell: Tell) -> Apply:
        profile, wish = state.known(), state.plan_wish

        def draft() -> MarketingPlan:
            team = self._onboarder(state)
            plan = team.draft_plan(
                profile, answers=state.answers, feedback=wish, previous=state.plan if wish else None
            )
            tell(CHECKING)
            return team.put_right(plan, profile, state.answers)

        plan, took = self._timed(draft)

        def apply(latest: OnboardingState) -> None:
            latest.plan, latest.plan_wish = plan, ""
            if wish:
                latest.plan_feedback.append(wish)
            latest.took["plan"] = took

        return apply

    def _retention(self, state: OnboardingState, tell: Tell) -> Apply:
        profile, wish = state.known(), state.retention_wish

        def draft() -> RetentionStrategy:
            team = self._onboarder(state)
            strategy = team.draft_retention(
                profile, answers=state.answers, feedback=wish, previous=state.retention if wish else None
            )
            if strategy.programs:
                tell(CHECKING)
            return team.put_right(strategy, profile, state.answers)

        strategy, took = self._timed(draft)

        def apply(latest: OnboardingState) -> None:
            latest.retention, latest.retention_wish = strategy, ""
            if wish:
                latest.retention_feedback.append(wish)
            latest.took["retention"] = took

        return apply


# What a new profile resets.
_INTERVIEW = (
    "understood", "answers", "rounds", "enough", "interview_done",
    "plan", "plan_wish", "plan_feedback", "plan_agreed",
    "retention", "retention_wish", "retention_feedback", "retention_agreed",
)  # fmt: skip


def _basis(state: OnboardingState, job: Job) -> str:
    return hashlib.sha256(state.model_dump_json(include=set(_BASIS[job])).encode()).hexdigest()


def read_sources(
    state: OnboardingState, store: OnboardingStore, client: httpx.Client | None, tell: Tell
) -> ReadResult:
    """Everything the team pointed at: their own words, documents, the website, the repository."""
    texts: list[SourceText] = []
    skipped: list[str] = []
    look = FoundLook()
    if state.description:
        texts.append(SourceText("description", "your description", state.description))
        tell("What you wrote")
    for name in state.documents:
        path = store.uploads / name
        if path.is_file():
            texts.append(read_document(name, path.read_bytes()))
            tell(name)
    if state.website:
        website = read_website(state.website, client=client, tell=tell)
        texts += website.texts
        skipped += website.skipped
        look = website.look
    if state.repository:
        repository = read_repository(state.repository, store.workdir, tell=tell)
        texts += repository.texts
        skipped += repository.skipped
    if not texts:
        raise OnboardingError("describe the product, or give its website, its repository or a document")
    return ReadResult(texts, skipped, look)
