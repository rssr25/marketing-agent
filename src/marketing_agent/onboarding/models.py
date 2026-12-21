"""What onboarding learns and decides: the product profile, the marketing plan, and the interview's state.

The profile and the plan are what the onboarding model returns, so every field has a default: a partial answer
still validates, and the deterministic code that turns them into project files decides what is usable.
"""

from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------- product profile


class Sourced(BaseModel):
    text: str
    source: str = Field(
        default="",
        description="Where it comes from: 'description', 'document <name>', 'website <url>', "
        "'repository <path>' or 'interview'",
    )


class DatedFact(BaseModel):
    key: str = Field(description="snake_case name, e.g. registration_opens_2027")
    date: dt.date
    what: str = ""
    source: str = ""


class Organization(BaseModel):
    name: str = ""
    website: str = ""
    imprint_url: str = ""
    privacy_url: str = ""
    contact_email: str = ""
    address: str = ""


class Audience(BaseModel):
    key: str = Field(description="snake_case id, e.g. teachers")
    name: str
    who: str = ""
    role: Literal["user", "buyer", "influencer", "gatekeeper", "partner", "press"] = "user"
    cares_about: list[str] = Field(default_factory=list)
    message: str = Field(
        default="", description="Why the product matters to this audience, in a sentence or two"
    )
    reach: list[str] = Field(
        default_factory=list, description="Where this audience can be reached: networks, lists, events, media"
    )
    minors: bool = Field(default=False, description="True if the audience includes children under 16")
    notes: str = ""


class FAQEntry(BaseModel):
    question: str
    answer: str


class Question(BaseModel):
    id: str = Field(description="short snake_case id")
    question: str
    why: str = Field(default="", description="What the answer changes in the marketing")
    priority: int = Field(
        default=2, ge=1, le=3, description="1: the plan would be guesswork without it; 3: nice to know"
    )


class ProductProfile(BaseModel):
    name: str = ""
    one_liner: str = ""
    description: str = ""
    organization: Organization = Field(default_factory=Organization)
    languages: list[str] = Field(default_factory=list, description="ISO 639-1 codes the audiences use")
    timezone: str = Field(default="", description="IANA timezone of the audiences, e.g. Europe/Berlin")
    links: dict[str, str] = Field(
        default_factory=dict,
        description="key -> absolute URL that appears in the sources (home, register, ...)",
    )
    dates: list[DatedFact] = Field(default_factory=list)
    facts: list[Sourced] = Field(default_factory=list)
    audiences: list[Audience] = Field(default_factory=list)
    journey: str = Field(
        default="", description="How people find, join and use the product; where they drop off"
    )
    usage_events: list[str] = Field(
        default_factory=list,
        description="What the product records per user that could trigger a message: progress, badges, "
        "inactivity",
    )
    data_available: list[str] = Field(
        default_factory=list, description="Numbers the team has or can export, e.g. registrations by source"
    )
    goals: list[str] = Field(
        default_factory=list, description="What the team wants to achieve, in their words"
    )
    voice: str = Field(
        default="", description="Tone guide in Markdown: how the product speaks to each audience"
    )
    claims: list[str] = Field(
        default_factory=list, description="Statements marketing may repeat, each backed by a source"
    )
    faq: list[FAQEntry] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)
    open_questions: list[Question] = Field(default_factory=list)


# --------------------------------------------------------------------------- marketing plan

PlanChannelKind = Literal["social", "email", "press", "print", "outreach"]


class PlannedChannel(BaseModel):
    name: str = Field(description="lowercase id: letters, digits, '-' or '_', e.g. instagram or newsletter")
    kind: PlanChannelKind
    network: str = Field(
        default="",
        description="instagram, facebook, linkedin, mastodon, bluesky, threads, x, email, newspaper, "
        "flyer, ...",
    )
    audiences: list[str] = Field(default_factory=list, description="audience keys from the profile")
    why: str = ""
    cadence: str = Field(default="", description="e.g. 'two posts a week from September to November'")


class PlannedPhase(BaseModel):
    name: str
    start: dt.date
    end: dt.date
    goal: str = ""
    why: str = ""
    channels: list[str] = Field(default_factory=list, description="names of social and email channels")
    weekly_budget: dict[str, int] = Field(
        default_factory=dict, description="items per week by kind: social_post, email_campaign, outreach"
    )


class PlannedMoment(BaseModel):
    id: str
    date: dt.date
    time: str = Field(default="09:00", description="local time, HH:MM")
    title: str
    brief: str = ""
    why: str = ""
    channels: list[str] = Field(default_factory=list)
    audience: str | None = Field(default=None, description="for email channels: one audience key")
    cta_link: str | None = Field(default=None, description="a key of the profile's links")


class Metric(BaseModel):
    name: str
    how: str = Field(default="", description="How it is measured, from which data")
    target: str = Field(default="", description="Only a target the team stated")


class RetentionIdea(BaseModel):
    event: str = Field(description="a usage event from the profile")
    audience: str = ""
    message: str = ""
    why: str = ""


class Need(BaseModel):
    what: str
    why: str = Field(default="", description="What it unlocks, or what goes wrong without it")
    impact: Literal["high", "medium", "low"] = "medium"
    category: Literal["access", "data", "content", "people", "legal"] = "content"


class MarketingPlan(BaseModel):
    strategy: str = Field(
        default="",
        description="Markdown, a few paragraphs: which audiences first and why, the main bets, what not "
        "to do",
    )
    channels: list[PlannedChannel] = Field(default_factory=list)
    phases: list[PlannedPhase] = Field(default_factory=list)
    moments: list[PlannedMoment] = Field(default_factory=list)
    metrics: list[Metric] = Field(default_factory=list)
    retention: list[RetentionIdea] = Field(default_factory=list)
    needs: list[Need] = Field(default_factory=list)


# --------------------------------------------------------------------------- interview state

ModelProvider = Literal["openrouter", "anthropic", "openai_compatible", "offline"]


class ModelChoice(BaseModel):
    provider: ModelProvider
    model: str = ""
    base_url: str = ""
    key_variable: str = Field(default="", description="the .env variable that holds the API key")
    max_tokens: int = Field(
        default=24_000,
        ge=1_000,
        le=200_000,
        description="the longest reply, a reasoning model's thinking included",
    )


class SourceRecord(BaseModel):
    kind: str
    ref: str
    title: str = ""
    chars: int = 0


class Answer(BaseModel):
    question_id: str
    question: str
    answer: str = ""
    skipped: bool = False


class BrandKit(BaseModel):
    provided: bool | None = Field(default=None, description="None until asked; False when there is no kit")
    colors: list[str] = Field(default_factory=list)
    fonts: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    notes: str = ""


class OnboardingState(BaseModel):
    version: int = 1
    model: ModelChoice | None = None
    description: str = ""
    website: str = ""
    repository: str = ""
    documents: list[str] = Field(default_factory=list)
    sources: list[SourceRecord] = Field(default_factory=list)
    skipped: list[str] = Field(default_factory=list)
    profile: ProductProfile | None = None
    answers: list[Answer] = Field(default_factory=list)
    interview_done: bool = False
    brand: BrandKit = Field(default_factory=BrandKit)
    plan: MarketingPlan | None = None
    plan_feedback: list[str] = Field(default_factory=list)
    created: list[str] = Field(default_factory=list)

    def step(self) -> str:
        """The first step that still needs the person."""
        if self.model is None:
            return "model"
        if self.profile is None:
            return "sources"
        if not self.interview_done:
            return "interview"
        if self.brand.provided is None:
            return "brand"
        if self.plan is None:
            return "plan"
        if not self.created:
            return "review"
        return "done"
