"""What onboarding learns and decides: the product profile, the marketing plan, the retention strategy, and
the interview's state.

The profile and the plan are what the onboarding model returns, so every field has a default: a partial answer
still validates, and the deterministic code that turns them into project files decides what is usable.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from marketing_agent.text import slug

# --------------------------------------------------------------------------- product profile


class Sourced(BaseModel):
    text: str
    source: str = Field(
        default="",
        description="Where it comes from: 'description', 'document <name>', 'website <url>', "
        "'repository <path>' or 'interview'",
    )


class DatedFact(BaseModel):
    key: str = Field(description="snake_case name, e.g. launch_2027")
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
    key: str = Field(description="snake_case id, e.g. customers")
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
    minors: bool = Field(
        default=False,
        description="True if children under 16 are among them and the product cannot tell them apart",
    )
    contact: str = Field(
        default="",
        description="Once they use the product: how it may reach them (email, in-app, push) and on what "
        "consent, or that it may not",
    )
    notes: str = ""


class FAQEntry(BaseModel):
    question: str
    answer: str


class Question(BaseModel):
    id: str = Field(description="short snake_case id")
    question: str = Field(
        description="one question as you would ask it across the table: at most twenty words, no brackets"
    )
    why: str = Field(
        default="",
        description="What the answer changes in the marketing, in a sentence; examples of an answer go here",
    )
    priority: int = Field(
        default=2, ge=1, le=3, description="1: the plan would be guesswork without it; 3: nice to know"
    )


class ProductEvent(BaseModel):
    name: str = Field(
        description="what the product records about one of its own users (a person or organisation with an "
        "account), e.g. 'site added' or 'lesson finished'"
    )
    details: str = Field(
        default="",
        description="what such a record holds, e.g. 'which lesson, when'; a description, never data about "
        "people",
    )
    source: str = ""


class ProductMessage(BaseModel):
    what: str = Field(description="a message the product already sends, e.g. 'sign-up confirmation'")
    to: str = Field(default="", description="audience key")
    channel: str = Field(default="", description="email, in-app, push, SMS, ...")
    source: str = ""


class ProductUsage(BaseModel):
    """How people use the product once they have joined: what retention is built on."""

    value: str = Field(default="", description="What each audience gets from the product")
    first_value: str = Field(
        default="",
        description="The moment someone first gets that value, as something the product can see, e.g. "
        "'the first report arrives'",
    )
    rhythm: str = Field(
        default="",
        description="How often a healthy user comes back by nature: daily, weekly, per project, yearly, "
        "seasonally, once",
    )
    lifespan: str = Field(
        default="", description="How long people typically keep using it, e.g. 'one season' or 'years'"
    )
    success: str = Field(
        default="",
        description="What the organisation needs from people who already use it: finishing, renewing, "
        "buying again, returning next season, recommending it",
    )
    drop_off: str = Field(default="", description="Where people stop, if known, and the evidence")
    channels: list[str] = Field(
        default_factory=list,
        description="How the product can reach people who use it (email, in-app, push, SMS) and who runs "
        "that",
    )
    sends_already: list[ProductMessage] = Field(default_factory=list)
    events: list[ProductEvent] = Field(default_factory=list)


class ProductProfile(BaseModel):
    language: str = Field(
        default="", description="The language this profile is written in, by its English name, e.g. German"
    )
    name: str = ""
    one_liner: str = ""
    description: str = ""
    organization: Organization = Field(default_factory=Organization)
    languages: list[str] = Field(
        default_factory=list, description="ISO 639-1 codes of what the audiences read, the main one first"
    )
    timezone: str = Field(default="", description="IANA timezone of the audiences, e.g. Europe/Berlin")
    links: dict[str, str] = Field(
        default_factory=dict,
        description="key -> absolute URL that appears in the sources (home, signup, ...)",
    )
    dates: list[DatedFact] = Field(default_factory=list)
    facts: list[Sourced] = Field(
        default_factory=list, description="What may be said in public, as on the product's own pages"
    )
    internal: list[str] = Field(
        default_factory=list,
        description="What only the team may know: numbers of the business, problems, what they tried and "
        "what came of it, what must never be said",
    )
    audiences: list[Audience] = Field(default_factory=list)
    journey: str = Field(default="", description="How people find the product and join")
    usage: ProductUsage = Field(default_factory=ProductUsage)
    data_available: list[str] = Field(
        default_factory=list, description="Numbers the team has or can export, e.g. orders by source"
    )
    result: str = Field(
        default="",
        description="What the team counts when marketing works, in one or two English words in the plural: "
        "sign-ups, orders, bookings, downloads, donations, enquiries",
    )
    goals: list[str] = Field(
        default_factory=list, description="What the team wants to achieve, in their words"
    )
    approvals: str = Field(
        default="", description="Who says OK to what goes out, and on which days, as the team said"
    )
    voice: str = Field(
        default="", description="Tone guide in Markdown: how the product speaks to each audience"
    )
    claims: list[str] = Field(
        default_factory=list, description="Statements marketing may repeat in public, each backed by a source"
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
    separate_lists: bool = Field(
        default=False,
        description="for kind email: true only if each audience has a mailing list of its own and gets its "
        "own emails; otherwise one list gets everything",
    )
    days_apart: int | None = Field(
        default=None,
        ge=1,
        le=366,
        description="for kind email: the fewest days between two emails to the same people, e.g. 7 or 28",
    )
    why: str = ""
    cadence: str = Field(default="", description="e.g. 'two posts a week from September to November'")


class Theme(BaseModel):
    name: str = Field(description="a subject to come back to, in a few plain words")
    why: str = Field(default="", description="what it gives the people who read it")
    first_line: str = Field(default="", description="how a post on it could begin, word for word")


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
    audience: str | None = Field(
        default=None, description="only for an email channel with separate_lists: whose list, an audience key"
    )
    cta_link: str | None = Field(default=None, description="a key of the profile's links")


class Metric(BaseModel):
    name: str
    how: str = Field(default="", description="How it is measured, from which data")
    target: str = Field(default="", description="Only a target the team stated")


class Need(BaseModel):
    what: str
    why: str = Field(default="", description="What it unlocks, or what goes wrong without it")
    impact: Literal["high", "medium", "low"] = "medium"
    category: Literal["access", "data", "content", "people", "legal"] = "content"


class MarketingPlan(BaseModel):
    headline: str = Field(
        default="",
        description="The whole plan in one plain sentence of at most twelve words, as you would say it to "
        "the team",
    )
    strategy: str = Field(
        default="",
        description="Markdown, a few paragraphs: which audiences first and why, the main bets, what not "
        "to do",
    )
    channels: list[PlannedChannel] = Field(default_factory=list)
    themes: list[Theme] = Field(
        default_factory=list, description="Three to five subjects the posts and emails take turns with"
    )
    messages_a_week: int | None = Field(
        default=None, ge=1, description="how many messages of all kinds the team can read and OK in a week"
    )
    phases: list[PlannedPhase] = Field(default_factory=list)
    moments: list[PlannedMoment] = Field(default_factory=list)
    metrics: list[Metric] = Field(default_factory=list)
    needs: list[Need] = Field(default_factory=list)


# --------------------------------------------------------------------------- retention strategy


class RetentionStage(BaseModel):
    audience: str = Field(description="audience key from the profile")
    stage: str = Field(
        description="a step in this audience's life with the product, in plain words and the product's own "
        "terms, e.g. 'joined, not started'"
    )
    how_to_tell: str = Field(default="", description="How the product's records show who is at this step")
    what_happens: str = Field(
        default="", description="What people at this step do or fail to do; say when it is an assumption"
    )
    lever: Literal["message", "product", "nothing"] = Field(
        default="nothing", description="Where the fix lies: a message, a change to the product, or nothing"
    )
    why: str = ""


_CHANNEL_WORDS = {
    "email": "email",
    "e_mail": "email",
    "mail": "email",
    "in_app": "in_app",
    "inapp": "in_app",
    "in_app_message": "in_app",
    "push": "push",
    "push_notification": "push",
    "sms": "sms",
    "text_message": "sms",
}


class PlannedMessage(BaseModel):
    when: str = Field(
        description="when it goes out, in a few plain words without names of events, e.g. 'three days after "
        "signing up'"
    )
    says: str = Field(description="what the message gives the person, in a sentence")


class PlannedVariable(BaseModel):
    name: str = Field(description="lowercase_with_underscores, e.g. first_name or next_lesson")
    means: str = Field(description="what the product fills in for each person, from what it records already")
    example: str = Field(description="an invented example value; never a real person's data")

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        """The name as a template writes it: lowercase letters, digits and _, starting with a letter."""
        # 36 leaves room for a suffix that keeps two names apart
        return slug(value, sep="_", max_len=36, fallback="value", letter_first=True)


class RetentionProgram(BaseModel):
    name: str
    audience: str = Field(description="audience key from the profile")
    stage: str = Field(default="", description="the stage it serves, named as in stages")
    need: str = Field(default="", description="What the person needs at that moment, from their side")
    trigger: str = Field(
        default="",
        description="What has happened, or not happened, when it goes out, or a date; in plain words, the "
        "names of events belong into events",
    )
    events: list[str] = Field(
        default_factory=list,
        description="names only: events from the profile's usage.events as written there, or a short name "
        "for one the product does not record yet",
    )
    channel: Literal["email", "in_app", "push", "sms"] = Field(
        description="the channel of the product that sends it"
    )
    messages: list[PlannedMessage] = Field(
        default_factory=list, description="each message in order, at most three; most programs need one"
    )
    variables: list[PlannedVariable] = Field(
        default_factory=list,
        description="what the product fills in per person, only where the text needs it and only from what "
        "the product records; often none",
    )
    link: str = Field(
        default="",
        description="key of the profile's links where the person does what the messages ask; the button of "
        "an email or in-app message leads there. Empty when no known link fits",
    )
    limits: str = Field(default="", description="How often at most, when not to send, when to stop")
    consent: str = Field(
        default="", description="A message the service needs in order to work, or the opt-in it relies on"
    )
    hypothesis: str = Field(
        default="", description="If we ..., then ..., because ...; in plain words, without names of events"
    )
    metric: str = Field(
        default="", description="The one number that shows whether it works, and over what time"
    )
    holdout_percent: int = Field(
        default=10, ge=0, le=50, description="share of eligible people who get nothing, to compare against"
    )
    priority: int = Field(default=2, ge=1, le=3, description="1: start with this one")

    @field_validator("channel", mode="before")
    @classmethod
    def _channel(cls, value: object) -> object:
        if isinstance(value, str):
            key = re.sub(r"[^a-z]+", "_", value.lower()).strip("_")
            return _CHANNEL_WORDS.get(key, value)
        return value

    @field_validator("messages", mode="before")
    @classmethod
    def _messages(cls, value: object) -> object:
        """Strategies drafted before messages were listed one by one held them as one text."""
        if isinstance(value, str):
            return [{"when": "", "says": value}] if value.strip() else []
        return value


class Rejected(BaseModel):
    message: str
    why: str = ""


class RetentionStrategy(BaseModel):
    headline: str = Field(
        default="",
        description="The decision in one plain sentence of at most twelve words, as you would say it to the "
        "team",
    )
    retained: str = Field(
        default="",
        description="Markdown: what a retained user means here, for each audience that matters, and the "
        "number that shows it",
    )
    stages: list[RetentionStage] = Field(default_factory=list)
    programs: list[RetentionProgram] = Field(
        default_factory=list,
        description="At most three to start, highest expected effect first; none when messages would not "
        "help",
    )
    not_sending: list[Rejected] = Field(
        default_factory=list, description="Messages you decided against, and why"
    )
    product_changes: list[str] = Field(
        default_factory=list, description="Problems the product itself should fix"
    )
    unknowns: list[str] = Field(
        default_factory=list,
        description="What is not known that would change this strategy, and how the team could find out",
    )


# --------------------------------------------------------------------------- a second look at both


class CheckedLine(BaseModel):
    id: str
    says: str = Field(default="", description="what it states or promises, in a few words; empty if nothing")
    backed_by: str = Field(default="", description="the words in known that say the same; empty if none do")
    instead: str = Field(default="", description="only if something is not backed: the whole line put right")


class FactCheck(BaseModel):
    lines: list[CheckedLine] = Field(default_factory=list, description="every line, in order")


# --------------------------------------------------------------------------- interview state

ModelProvider = Literal["openrouter", "anthropic", "claude_code", "openai_compatible", "offline"]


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
    worked_in: bool = Field(default=False, description="the profile says what this answer says")


class FoundLook(BaseModel):
    """What the website shows of the brand: a first guess that the person confirms or changes."""

    colors: list[str] = Field(default_factory=list, description="hex codes, the likeliest main colour first")
    fonts: list[str] = Field(default_factory=list)
    logos: list[str] = Field(default_factory=list, description="https addresses of images mail programs show")
    notes: list[str] = Field(default_factory=list)


class BrandKit(BaseModel):
    provided: bool | None = Field(default=None, description="None until asked; False without a brand")
    colors: list[str] = Field(default_factory=list)
    fonts: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    notes: str = ""
    logo_url: str = Field(default="", description="https address of the logo, where mail clients can load it")


# The interview's pages in order. The language model is asked for in between, when it is first needed.
Step = Literal["product", "model", "questions", "look", "plan", "keep", "start"]
# What the team does in the background, each with one call to the model.
Job = Literal["read", "answers", "plan", "retention"]
ROUNDS = 2  # the questions, and once more what the answers opened


class OnboardingState(BaseModel):
    """Everything the interview knows. Both sides read from it what is next: :meth:`step` for the person,
    :meth:`todo` for the team."""

    version: int = 2
    model: ModelChoice | None = None
    description: str = ""
    website: str = ""
    repository: str = ""
    documents: list[str] = Field(default_factory=list)
    read_again: bool = Field(default=False, description="the sources are to be read again")
    sources: list[SourceRecord] = Field(default_factory=list)
    skipped: list[str] = Field(default_factory=list)
    found: FoundLook = Field(default_factory=FoundLook)
    profile: ProductProfile | None = None
    understood: bool = Field(default=False, description="the person has seen what was understood so far")
    answers: list[Answer] = Field(default_factory=list)
    rounds: int = Field(default=0, description="how often answers were worked in")
    enough: bool = Field(default=False, description="the person wants no more questions")
    interview_done: bool = False
    brand: BrandKit = Field(default_factory=BrandKit)
    sender: dict[str, str] = Field(
        default_factory=dict,
        description="who sends the emails, by field of Organization, as the person put it",
    )
    links: dict[str, str] = Field(default_factory=dict, description="pages the person added")
    timezone: str = Field(default="", description="the computer's, for a product whose own nobody named")
    plan: MarketingPlan | None = None
    plan_wish: str = Field(default="", description="what the plan is still to be changed for")
    plan_feedback: list[str] = Field(default_factory=list)
    plan_agreed: bool = False
    retention: RetentionStrategy | None = None
    retention_wish: str = ""
    retention_feedback: list[str] = Field(default_factory=list)
    retention_agreed: bool = False
    created: list[str] = Field(default_factory=list)
    took: dict[str, float] = Field(default_factory=dict, description="seconds the model last needed, by job")

    @model_validator(mode="before")
    @classmethod
    def _from_version_1(cls, data: Any) -> Any:
        """Version 1 worked every answer in at once and had no separate OK for the plans."""
        if not isinstance(data, dict) or data.get("version", 2) != 1:
            return data
        answers = [{**a, "worked_in": True} for a in data.get("answers") or []]
        agreed = data.get("plan") is not None and data.get("retention") is not None
        return {
            **data,
            "version": 2,
            "answers": answers,
            "understood": True,
            "rounds": 1,
            "plan_agreed": agreed,
            "retention_agreed": agreed,
        }

    def has_sources(self) -> bool:
        return bool(self.description or self.website or self.repository or self.documents)

    def known(self) -> ProductProfile:
        """The profile, with what the person filled in themselves in place of what was read."""
        assert self.profile is not None
        return self.profile.model_copy(
            update={
                "organization": self.profile.organization.model_copy(update=self.sender),
                "links": {**self.profile.links, **self.links},
                "timezone": self.profile.timezone or self.timezone,
            }
        )

    def to_ask(self) -> list[Question]:
        """The questions that were neither answered nor skipped."""
        settled = {a.question_id for a in self.answers}
        questions = self.profile.open_questions if self.profile else []
        return [q for q in questions if q.id not in settled]

    def step(self) -> Step:
        """The page that needs the person next."""
        if not self.has_sources() and self.profile is None:
            return "product"
        if self.model is None:
            return "model"
        if self.profile is None or self.read_again:
            return "product"
        if not self.interview_done:
            return "questions"
        if self.brand.provided is None:
            return "look"
        if not self.plan_agreed:
            return "plan"
        if not self.retention_agreed:
            return "keep"
        return "start"

    def todo(self) -> Job | None:
        """What the team can do now without the person."""
        if self.model is None:
            return None
        if self.profile is None or self.read_again:
            return "read" if self.has_sources() else None
        if not self.interview_done:
            return None
        if any(not (a.worked_in or a.skipped) for a in self.answers):
            return "answers"
        if self.plan is None or self.plan_wish:
            return "plan"
        if self.retention is None or self.retention_wish:
            return "retention"
        return None
