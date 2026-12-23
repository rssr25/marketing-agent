"""The onboarding agent: learns the product from its sources and an interview, then drafts the marketing plan
and the retention strategy.

It reads untrusted text (websites, repositories, documents) and therefore has no adapters: it only talks
to the language model. What it drafts becomes project files only when a person reviews it and creates the
project.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from marketing_agent.agents.base import context_block, render_prompt
from marketing_agent.config import LLMProviderConfig
from marketing_agent.dates import first_weekday, moving_days
from marketing_agent.errors import OnboardingError
from marketing_agent.languages import language_name
from marketing_agent.llm import LLMProvider, build_provider, complete_json
from marketing_agent.onboarding.models import (
    Answer,
    MarketingPlan,
    ModelChoice,
    ProductProfile,
    Question,
    RetentionStrategy,
)
from marketing_agent.onboarding.sources import SourceText
from marketing_agent.text import slug as text_slug

SOURCE_BUDGET = 120_000
MAX_OPEN_QUESTIONS = 8  # one page each, so more would tire people before the plan
MAX_FOLLOW_UPS = 3
# The last question of the first round, which brings up what nobody thought to ask. The model puts it in the
# team's language; this is for when it does not.
CLOSING = Question(
    id="anything_else",
    question="What did I not ask that I should know?",
    why="Weeks when you are closed or very busy, why people stop coming, what you tried before and what came "
    "of it, what we must never say. A few words on each are enough.",
    priority=3,
)
PLAN_MONTHS = 12
KEY_VARIABLES = {
    "openrouter": "OPENROUTER_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openai_compatible": "LLM_API_KEY",
}
_SOURCE_ORDER = {"description": 0, "document": 1, "website": 2, "repository": 3}
# A bracket that only says where something was read, "(website https://…)", "(source: document facts.md)" or
# "(interview)", or which field of the profile it comes from, "(usage.sends_already)".
_SOURCE = r"(?:website|repository|document|description|interview)"
_SOURCE_NOTE = re.compile(
    rf"\s*\((?:sources?:\s*[^()]*|{_SOURCE}\s+[^()\s]*[./][^()]*"
    rf"|{_SOURCE}(?:\s*(?:,|and|&|/)\s*{_SOURCE})*"
    r"|(?:profile[. ])?usage\.\w+[^()]*)(?:\([^()]*\)[^()]*)*\)",
    re.IGNORECASE,
)


# A reasoning model can take ten minutes and more for a long reply; a timeout makes it start over.
MODEL_TIMEOUT_SECONDS = 900.0


def slug(value: str, *, fallback: str = "item", sep: str = "_", max_len: int = 64) -> str:
    return text_slug(value, sep=sep, max_len=max_len, fallback=fallback, letter_first=True)


def unique(value: str, taken: set[str], sep: str = "_") -> str:
    candidate, n = value, 2
    while candidate in taken:
        candidate = f"{value}{sep}{n}"
        n += 1
    taken.add(candidate)
    return candidate


# --------------------------------------------------------------------------- model access


def provider_config(choice: ModelChoice, api_key: str | None) -> LLMProviderConfig:
    """The provider settings onboarding itself uses (the project's config refers to the key by variable)."""
    if choice.provider == "offline":
        return LLMProviderConfig(type="fake")
    if not choice.model:
        raise OnboardingError("choose a model")
    if choice.provider != "openai_compatible" and not api_key:
        raise OnboardingError(f"{choice.provider} needs an API key")
    return LLMProviderConfig(
        type=choice.provider,
        model=choice.model,
        api_key=api_key or None,
        base_url=choice.base_url or None,
        max_tokens=choice.max_tokens,
        timeout_seconds=MODEL_TIMEOUT_SECONDS,
    )


def build_onboarding_provider(choice: ModelChoice, api_key: str | None) -> LLMProvider:
    return build_provider("onboarding", provider_config(choice, api_key))


def models_to_choose(choice: ModelChoice, api_key: str | None) -> list[str]:
    """What the service offers to someone who has not named a model yet."""
    anything = choice.model_copy(update={"model": "any"})  # the adapters want one before they are asked
    return build_onboarding_provider(anything, api_key).models()


def tidy_text(text: str) -> str:
    """Without the notes on its source that some models put into every sentence."""
    return _SOURCE_NOTE.sub("", text).strip()


def tidy_texts(value: Any) -> Any:
    """:func:`tidy_text` for every text in what a model returned."""
    if isinstance(value, str):
        return tidy_text(value)
    if isinstance(value, dict):
        return {key: tidy_texts(entry) for key, entry in value.items()}
    return [tidy_texts(entry) for entry in value] if isinstance(value, list) else value


# --------------------------------------------------------------------------- tidying model output


def source_bundle(
    texts: list[SourceText], budget: int = SOURCE_BUDGET
) -> tuple[list[dict[str, str]], list[str]]:
    """The sources for the prompt, the team's own words first, cut to a total size budget."""
    ordered = sorted(texts, key=lambda t: _SOURCE_ORDER.get(t.kind, 9))
    bundle: list[dict[str, str]] = []
    omitted: list[str] = []
    used = 0
    for text in ordered:
        room = budget - used
        if room <= 200:
            omitted.append(f"{text.kind} {text.ref}")
            continue
        body = text.text[:room]
        bundle.append({"kind": text.kind, "ref": text.ref, "title": text.title, "text": body})
        used += len(body)
    return bundle, omitted


def tidy_profile(profile: ProductProfile, answers: list[Answer] | None = None) -> ProductProfile:
    """Make keys usable as identifiers, drop links that are not URLs and questions already asked, and leave
    out where each thing was read: people who read these texts are no longer looking at the sources."""
    profile = ProductProfile.model_validate(tidy_texts(profile.model_dump()))
    profile.language = language_name(profile.language.strip())
    if not any(c.isdigit() for c in profile.organization.address):
        profile.organization.address = ""  # a town, not an address the post finds: the person is asked for it
    languages = []
    for code in profile.languages:
        code = code.strip().lower()[:2]
        if len(code) == 2 and code.isalpha() and code not in languages:
            languages.append(code)
    profile.languages = languages or ["en"]
    try:
        if profile.timezone:
            ZoneInfo(profile.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        profile.timezone = ""
    links: dict[str, str] = {}
    taken: set[str] = set()
    for key, url in profile.links.items():
        url = url.strip()
        if url.startswith(("https://", "http://")):
            links[unique(slug(key, fallback="link"), taken)] = url
    profile.links = links
    taken = set()
    for fact in profile.dates:
        fact.key = unique(slug(fact.key, fallback="date"), taken)
    taken = set()
    for audience in profile.audiences:
        audience.key = unique(slug(audience.key or audience.name, fallback="audience"), taken)
    asked_ids = {a.question_id for a in answers or []}
    asked_texts = {a.question.strip().lower() for a in answers or []}
    questions, taken = [], set()
    for question in profile.open_questions:
        if question.id in asked_ids or question.question.strip().lower() in asked_texts:
            continue
        question.id = unique(slug(question.id or question.question, fallback="q"), taken | asked_ids)
        questions.append(question)
    questions.sort(key=lambda q: q.priority)
    profile.open_questions = questions[:MAX_OPEN_QUESTIONS]
    profile.hashtags = [h.strip().lstrip("#") for h in profile.hashtags if h.strip().lstrip("#")]
    return profile


# --------------------------------------------------------------------------- the agent


class Onboarder:
    def __init__(self, provider: LLMProvider, *, today: date) -> None:
        self.provider = provider
        self.today = today

    def _ask(self, prompt: str, context: dict[str, Any], schema: Any, **values: Any) -> Any:
        system = render_prompt(prompt, **values)
        return complete_json(self.provider, system=system, user=context_block(context), schema=schema)

    @staticmethod
    def _day(value: date) -> str:
        """With its weekday, which models get wrong."""
        return f"{value.isoformat()} {value:%A}"

    def _calendar(self) -> dict[str, Any]:
        """What a plan needs to know of the months ahead to put things on the right day."""
        months, moving = {}, []
        for n in range(PLAN_MONTHS + 1):
            years, month = divmod(self.today.month - 1 + n, 12)
            first = sorted(first_weekday(self.today.year + years, month + 1, w) for w in range(7))
            months[f"{first[0]:%B %Y}"] = ", ".join(f"{d:%A} {d.day}" for d in first)
        for year in (self.today.year, self.today.year + 1):
            for name, value in sorted(moving_days(year).items(), key=lambda kv: kv[1]):
                if 0 <= (value - self.today).days <= 366:
                    moving.append(f"{self._day(value)}: {name}")
        return {"first_weekday_of_each_month": months, "days_that_move": moving}

    @staticmethod
    def _known(profile: ProductProfile, answers: list[Answer]) -> dict[str, Any]:
        """What the interview brought, and what stayed open."""
        return {
            "profile": profile.model_dump(mode="json", exclude={"open_questions"}),
            "interview": [a.model_dump(include={"question", "answer"}) for a in answers if not a.skipped],
            "unanswered_questions": [a.question for a in answers if a.skipped]
            + [q.question for q in profile.open_questions],
        }

    def draft_profile(self, texts: list[SourceText]) -> ProductProfile:
        if not texts:
            raise OnboardingError("there is nothing to read yet: describe the product or give a source")
        sources, omitted = source_bundle(texts)
        context = {"today": self._day(self.today), "sources": sources, "not_included": omitted}
        profile = self._ask(
            "onboarding_profile",
            context,
            ProductProfile,
            max_questions=MAX_OPEN_QUESTIONS - 1,
            closing=CLOSING,
        )
        last = next((q for q in profile.open_questions if q.id == CLOSING.id), CLOSING)
        profile.open_questions = [q for q in profile.open_questions if q is not last]
        profile = tidy_profile(profile)
        profile.open_questions = [*profile.open_questions[: MAX_OPEN_QUESTIONS - 1], last]
        return profile

    def apply_answers(
        self, profile: ProductProfile, answers: list[Answer], *, follow_ups: int = 0
    ) -> ProductProfile:
        """Work the answers the profile does not know yet into it, all at once. Up to ``follow_ups`` new
        questions may come back."""
        kept = {"question", "answer", "skipped"}
        context = {
            "today": self._day(self.today),
            "profile": profile.model_dump(mode="json"),
            "new_answers": [a.model_dump(include=kept) for a in answers if not a.worked_in],
            "earlier_answers": [a.model_dump(include=kept) for a in answers if a.worked_in],
        }
        updated: ProductProfile = self._ask(
            "onboarding_answers",
            context,
            ProductProfile,
            max_questions=follow_ups,
            language=profile.language,
        )
        updated = tidy_profile(updated, answers)
        updated.open_questions = updated.open_questions[:follow_ups]
        return updated

    def draft_plan(
        self,
        profile: ProductProfile,
        *,
        answers: list[Answer],
        feedback: str = "",
        previous: MarketingPlan | None = None,
    ) -> MarketingPlan:
        context: dict[str, Any] = {
            "today": self._day(self.today),
            "months": PLAN_MONTHS,
            "calendar": self._calendar(),
            **self._known(profile, answers),
        }
        if feedback:
            context["feedback_on_previous_plan"] = feedback
        if previous is not None:
            context["previous_plan"] = previous.model_dump(mode="json")
        plan = self._ask(
            "onboarding_plan",
            context,
            MarketingPlan,
            product=profile.name or "the product",
            language=profile.language,
            months=PLAN_MONTHS,
            revising=bool(feedback),
        )
        return MarketingPlan.model_validate(tidy_texts(plan.model_dump()))

    def draft_retention(
        self,
        profile: ProductProfile,
        *,
        answers: list[Answer],
        feedback: str = "",
        previous: RetentionStrategy | None = None,
    ) -> RetentionStrategy:
        """How the product keeps the people who use it, and whether messages are part of that."""
        context: dict[str, Any] = {"today": self._day(self.today), **self._known(profile, answers)}
        if feedback:
            context["feedback_on_previous_strategy"] = feedback
        if previous is not None:
            context["previous_strategy"] = previous.model_dump(mode="json")
        drafted = self._ask(
            "onboarding_retention",
            context,
            RetentionStrategy,
            product=profile.name or "the product",
            language=profile.language,
            revising=bool(feedback),
        )
        strategy = RetentionStrategy.model_validate(tidy_texts(drafted.model_dump()))
        strategy.programs.sort(key=lambda p: p.priority)
        return strategy
