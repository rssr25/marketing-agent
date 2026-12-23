"""Retention programs: messages the product sends to the people who already use it.

``retention.yaml`` lists the programs a team agreed on (onboarding drafts it from the retention strategy). For
each message of an active program the planner creates one item per language: a template that the writer
drafts, the checker checks and a person approves. The publisher then hands it to the product through a
product channel. The product fills in the template's variables for each person who qualifies, leaves out the
comparison group and sends it. Data about people never reaches this system or a model: a template holds
variables where it needs something about the person.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from marketing_agent.errors import ConfigError
from marketing_agent.models import Content

ProductChannelKind = Literal["email", "in_app", "push", "sms"]
PRODUCT_CHANNELS: tuple[str, ...] = ("email", "in_app", "push", "sms")
# Channels that reach a person outside the product. None of them goes to an audience with children under 16.
DIRECT_CHANNELS = frozenset({"email", "push", "sms"})
# Channels where the call to action is a button rather than a link in the text.
BUTTON_CHANNELS = frozenset({"email", "in_app"})
# Lengths that fit common phone screens and one SMS; retention.yaml can set the product's own under limits.
DEFAULT_LIMITS: dict[str, dict[str, int]] = {
    "push": {"title": 50, "body": 150},
    "in_app": {"title": 60, "body": 300},
    "sms": {"body": 160},
    "email": {},
}
VARIABLE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VARIABLE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
PAYLOAD_SCHEMA = 1
# Every email template links to the person's own way to stop such emails; the product fills it in.
UNSUBSCRIBE_VARIABLE = "unsubscribe_url"
_FILLED = ("subject", "preheader", "headline", "body", "cta_label", "sign_off", "footer_note")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_id(value: str) -> str:
    if not _ID.match(value):
        raise ValueError(f"{value!r} must be lowercase letters, digits, '-' or '_' (at most 64)")
    return value


class TemplateVariable(_Strict):
    name: str = Field(description="lowercase letters, digits and _; a template writes it as {{ name }}")
    means: str = Field(
        description="what the product puts in for each person, e.g. 'the first name they gave'"
    )
    example: str = Field(
        description="an invented value for previews and length checks; never a real person's data"
    )

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _VARIABLE_NAME.match(value):
            raise ValueError(f"variable {value!r} must be lowercase letters, digits or _ (at most 40)")
        return value


class ProgramMessage(_Strict):
    id: str
    when: str = Field(description="when it goes out, counted from the program's trigger")
    says: str = Field(description="what the message is for: the brief the writer follows")

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        return _check_id(value)


class RetentionAudience(_Strict):
    name: str = ""
    minors: bool = Field(description="true if the audience includes children under 16; say so explicitly")
    description: str = ""


class RetentionProgram(_Strict):
    id: str
    name: str
    active: bool = True
    audience: str
    channel: ProductChannelKind
    languages: list[str] = Field(default_factory=list, description="default: the project's default language")
    stage: str = ""
    need: str = ""
    trigger: str = Field(description="who qualifies and when, in terms of what the product records")
    events: list[str] = Field(default_factory=list)
    limits: str = Field(default="", description="how often at most, when not to send, when to stop")
    consent: str = ""
    hypothesis: str = ""
    metric: str = ""
    holdout_percent: int = Field(default=10, ge=0, le=50)
    cta_link: str | None = Field(default=None, description="a key of facts.links")
    variables: list[TemplateVariable] = Field(default_factory=list)
    messages: list[ProgramMessage] = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        return _check_id(value)

    @model_validator(mode="after")
    def _unique(self) -> RetentionProgram:
        for label, names in (
            ("message", [m.id for m in self.messages]),
            ("variable", [v.name for v in self.variables]),
        ):
            if len(names) != len(set(names)):
                raise ValueError(f"program {self.id!r} has duplicate {label} names")
        return self


class ChannelLimits(_Strict):
    title: int | None = Field(default=None, ge=10)
    body: int | None = Field(default=None, ge=20)


class RetentionPlan(_Strict):
    hand_off: str | None = Field(
        default=None, description="the product channel in config.yaml that approved templates go to"
    )
    limits: dict[ProductChannelKind, ChannelLimits] = Field(default_factory=dict)
    audiences: dict[str, RetentionAudience] = Field(default_factory=dict)
    programs: list[RetentionProgram] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> RetentionPlan:
        ids = [p.id for p in self.programs]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate program ids")
        for program in self.programs:
            audience = self.audiences.get(program.audience)
            if audience is None:
                raise ValueError(
                    f"program {program.id!r}: audience {program.audience!r} is not under audiences"
                )
            if audience.minors and program.channel in DIRECT_CHANNELS:
                raise ValueError(
                    f"program {program.id!r}: {program.channel} to {program.audience!r}, an audience with "
                    "children under 16; only in_app messages may go to them"
                )
        return self

    def active(self) -> list[RetentionProgram]:
        return [p for p in self.programs if p.active]

    def current_spec(
        self, program_id: str, message_id: str, *, email_subject_max: int
    ) -> TemplateSpec | None:
        """The template as the file asks for it now; None when its program is gone or switched off, or the
        message is gone."""
        program = next((p for p in self.active() if p.id == program_id), None)
        message = next((m for m in program.messages if m.id == message_id), None) if program else None
        if program is None or message is None:
            return None
        return spec_for(self, program, message, email_subject_max=email_subject_max)

    def limits_for(self, channel: str, *, email_subject_max: int) -> tuple[int | None, int | None]:
        """The longest title (an email's subject) and body for ``channel``."""
        defaults = DEFAULT_LIMITS.get(channel, {})
        own = self.limits.get(channel)  # type: ignore[call-overload]
        title = own.title if own and own.title else defaults.get("title")
        body = own.body if own and own.body else defaults.get("body")
        if channel == "email":
            title = own.title if own and own.title else email_subject_max
        return title, body


def empty_retention() -> RetentionPlan:
    return RetentionPlan()


def load_retention(
    path: Path | None,
    *,
    languages: Collection[str],
    channels: Mapping[str, str],
    links: Collection[str] | None = None,
) -> RetentionPlan:
    """Read and check ``retention.yaml``. ``channels`` maps each enabled channel to its kind."""
    if path is None:
        return empty_retention()
    if not path.exists():
        raise ConfigError(f"retention programs not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        plan = RetentionPlan.model_validate(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(f"cannot parse {path}: {exc}") from exc
    except ValidationError as exc:
        raise ConfigError(f"invalid retention programs {path}:\n{exc}") from exc
    problems: list[str] = []
    active = plan.active()
    if active:
        if not plan.hand_off:
            problems.append("hand_off must name the product channel that approved templates go to")
        elif channels.get(plan.hand_off) != "product":
            problems.append(f"hand_off {plan.hand_off!r} is not an enabled channel of kind 'product'")
    for program in active:
        unknown = sorted(set(program.languages) - set(languages))
        if unknown:
            problems.append(f"program {program.id!r}: languages {unknown} are not in project.languages")
        if links is not None and program.cta_link and program.cta_link not in links:
            problems.append(f"program {program.id!r}: cta_link {program.cta_link!r} is not in facts.links")
    if problems:
        raise ConfigError(f"invalid retention programs {path}: " + "; ".join(problems))
    return plan


# --------------------------------------------------------------------------- templates


class TemplateSpec(BaseModel):
    """What one template is for, as it was when the item was planned. Stored with the item, so the writer,
    the checker and the hand-off all see the version a person approved."""

    program: str
    program_name: str
    message: str
    when: str
    says: str
    channel: ProductChannelKind
    audience: str
    audience_name: str = ""
    minors: bool
    stage: str = ""
    need: str = ""
    trigger: str = ""
    events: list[str] = Field(default_factory=list)
    limits: str = ""
    consent: str = ""
    hypothesis: str = ""
    metric: str = ""
    holdout_percent: int = 10
    variables: list[TemplateVariable] = Field(default_factory=list)
    max_title: int | None = None
    max_body: int | None = None
    version: str = ""

    @property
    def key(self) -> str:
        return f"{self.program}/{self.message}"

    def variable_names(self) -> list[str]:
        return [v.name for v in self.variables]


def spec_for(
    plan: RetentionPlan, program: RetentionProgram, message: ProgramMessage, *, email_subject_max: int
) -> TemplateSpec:
    audience = plan.audiences[program.audience]
    max_title, max_body = plan.limits_for(program.channel, email_subject_max=email_subject_max)
    spec = TemplateSpec(
        program=program.id,
        program_name=program.name,
        message=message.id,
        when=message.when,
        says=message.says,
        channel=program.channel,
        audience=program.audience,
        audience_name=audience.name,
        minors=audience.minors,
        stage=program.stage,
        need=program.need,
        trigger=program.trigger,
        events=program.events,
        limits=program.limits,
        consent=program.consent,
        hypothesis=program.hypothesis,
        metric=program.metric,
        holdout_percent=program.holdout_percent,
        variables=program.variables,
        max_title=max_title,
        max_body=max_body,
    )
    payload = json.dumps(
        [spec.model_dump(mode="json", exclude={"version"}), program.cta_link],
        sort_keys=True,
        ensure_ascii=False,
    )
    return spec.model_copy(update={"version": hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]})


def spec_of(brief: Mapping[str, Any] | None) -> TemplateSpec | None:
    raw = (brief or {}).get("template")
    return TemplateSpec.model_validate(raw) if raw else None


def used_variables(text: str) -> list[str]:
    return list(dict.fromkeys(m.group(1) for m in VARIABLE.finditer(text or "")))


def fill(text: str, spec: TemplateSpec, values: Mapping[str, str] | None = None) -> str:
    """The text with each declared variable replaced by ``values`` or else its example."""
    known = {v.name: v.example for v in spec.variables}
    if values:
        known.update(values)
    return VARIABLE.sub(lambda m: known.get(m.group(1), m.group(0)), text or "")


def fill_content(content: Content, spec: TemplateSpec, values: Mapping[str, str] | None = None) -> Content:
    """The template as one person would get it: every text field with the variables filled in."""
    update = {key: fill(getattr(content, key), spec, values) for key in _FILLED if getattr(content, key)}
    return content.model_copy(update=update)


def blank(text: str, spec: TemplateSpec) -> str:
    """The text with each declared variable replaced by an ellipsis, for checks that must not judge the
    invented examples (dates, links)."""
    names = set(spec.variable_names())
    return VARIABLE.sub(lambda m: "…" if m.group(1) in names else m.group(0), text or "")


def hand_off_payload(
    *,
    item_id: str,
    language: str,
    content_hash: str,
    spec: TemplateSpec,
    content: Content,
    approved_at: datetime | None,
    html: str | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    """What a product channel delivers to the product: docs/retention.md describes every field. For an
    email, ``html`` and ``text`` are the finished email, with the variables still in place."""
    variables = [v.model_dump(mode="json") for v in spec.variables]
    if spec.channel == "email" and UNSUBSCRIBE_VARIABLE not in spec.variable_names():
        variables.append(
            {
                "name": UNSUBSCRIBE_VARIABLE,
                "means": "the person's own link to stop these emails, from the product",
                "example": "https://example.org/unsubscribe/…",
            }
        )
    cta = None
    if content.cta_url and content.cta_label:
        cta = {"label": content.cta_label, "url": content.cta_url}
    return {
        "event": "retention_template.approved",
        "schema": PAYLOAD_SCHEMA,
        "template": f"{spec.key}/{language}",
        "version": content_hash,
        "item_id": item_id,
        "program": {
            "id": spec.program,
            "name": spec.program_name,
            "audience": spec.audience,
            "stage": spec.stage,
            "trigger": spec.trigger,
            "events": spec.events,
            "limits": spec.limits,
            "consent": spec.consent,
            "hypothesis": spec.hypothesis,
            "metric": spec.metric,
            "holdout_percent": spec.holdout_percent,
        },
        "message": {"id": spec.message, "when": spec.when},
        "channel": spec.channel,
        "language": language,
        "title": content.subject or "",
        "preheader": content.preheader or "",
        "headline": content.headline or "",
        "body": content.body,
        "body_format": "markdown" if spec.channel == "email" else "text",
        "cta": cta,
        "sign_off": content.sign_off or "",
        "footer_note": content.footer_note or "",
        "html": html,
        "text": text,
        "variables": variables,
        "approved_at": approved_at.isoformat() if approved_at else None,
    }
