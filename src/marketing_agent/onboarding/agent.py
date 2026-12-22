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
from marketing_agent.errors import OnboardingError
from marketing_agent.llm import LLMProvider, build_provider, complete_json
from marketing_agent.onboarding.models import (
    Answer,
    BrandKit,
    MarketingPlan,
    ModelChoice,
    ProductProfile,
    RetentionStrategy,
)
from marketing_agent.onboarding.sources import SourceText

SOURCE_BUDGET = 120_000
MAX_OPEN_QUESTIONS = 12
PLAN_MONTHS = 12
KEY_VARIABLES = {
    "openrouter": "OPENROUTER_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openai_compatible": "LLM_API_KEY",
}
_SOURCE_ORDER = {"description": 0, "document": 1, "website": 2, "repository": 3}
_KEY = re.compile(r"[^a-z0-9]+")


# A reasoning model can take ten minutes and more for a long reply; a timeout makes it start over.
MODEL_TIMEOUT_SECONDS = 900.0


def slug(value: str, *, fallback: str = "item", sep: str = "_") -> str:
    cleaned = _KEY.sub(sep, value.lower()).strip(sep)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}{sep}{cleaned}".strip(sep)
    return cleaned[:64].rstrip(sep)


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
    """Make keys usable as identifiers, drop links that are not URLs and questions already asked."""
    profile = profile.model_copy(deep=True)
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

    def draft_profile(self, texts: list[SourceText]) -> ProductProfile:
        if not texts:
            raise OnboardingError("there is nothing to read yet: describe the product or give a source")
        sources, omitted = source_bundle(texts)
        context = {"today": self.today.isoformat(), "sources": sources, "not_included": omitted}
        profile = self._ask("onboarding_profile", context, ProductProfile, max_questions=MAX_OPEN_QUESTIONS)
        return tidy_profile(profile)

    def apply_answer(self, profile: ProductProfile, answers: list[Answer]) -> ProductProfile:
        """Fold the latest answer (the last of ``answers``) into the profile."""
        latest = answers[-1]
        context = {
            "today": self.today.isoformat(),
            "profile": profile.model_dump(mode="json"),
            "question": latest.question,
            "answer": latest.answer,
            "skipped": latest.skipped,
            "earlier_answers": [a.model_dump(mode="json") for a in answers[:-1]],
        }
        updated = self._ask("onboarding_answer", context, ProductProfile, max_questions=MAX_OPEN_QUESTIONS)
        return tidy_profile(updated, answers)

    def draft_plan(
        self,
        profile: ProductProfile,
        *,
        brand: BrandKit,
        answers: list[Answer],
        feedback: str = "",
        previous: MarketingPlan | None = None,
    ) -> MarketingPlan:
        context: dict[str, Any] = {
            "today": self.today.isoformat(),
            "months": PLAN_MONTHS,
            "profile": profile.model_dump(mode="json", exclude={"open_questions"}),
            "unanswered_questions": [q.question for q in profile.open_questions],
            "interview": [a.model_dump(mode="json") for a in answers if not a.skipped],
            "brand_kit": "provided" if brand.provided else "none yet",
        }
        if feedback:
            context["feedback_on_previous_plan"] = feedback
        if previous is not None:
            context["previous_plan"] = previous.model_dump(mode="json")
        return self._ask(
            "onboarding_plan",
            context,
            MarketingPlan,
            product=profile.name or "the product",
            months=PLAN_MONTHS,
            revising=bool(feedback),
        )

    def draft_retention(
        self,
        profile: ProductProfile,
        *,
        answers: list[Answer],
        feedback: str = "",
        previous: RetentionStrategy | None = None,
    ) -> RetentionStrategy:
        """How the product keeps the people who use it, and whether messages are part of that."""
        context: dict[str, Any] = {
            "today": self.today.isoformat(),
            "profile": profile.model_dump(mode="json", exclude={"open_questions"}),
            "unanswered_questions": [q.question for q in profile.open_questions],
            "interview": [a.model_dump(mode="json") for a in answers if not a.skipped],
        }
        if feedback:
            context["feedback_on_previous_strategy"] = feedback
        if previous is not None:
            context["previous_strategy"] = previous.model_dump(mode="json")
        strategy: RetentionStrategy = self._ask(
            "onboarding_retention",
            context,
            RetentionStrategy,
            product=profile.name or "the product",
            revising=bool(feedback),
        )
        strategy.programs.sort(key=lambda p: p.priority)
        return strategy
