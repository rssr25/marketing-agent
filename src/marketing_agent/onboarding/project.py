"""Turn the onboarding result into a project: config, knowledge base, season plan, retention programs and
strategy, and a checklist of needs.

The files are the ones people otherwise write by hand (docs/configuration.md). They are rendered into a
staging folder and loaded exactly as ``serve`` loads them before anything is copied into the project. Every
channel starts with the ``console`` adapter: nothing is posted or sent until someone connects a real account.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from marketing_agent.channels.base import NETWORK_MAX_LENGTH
from marketing_agent.config import RESERVED_CHANNELS, load_config
from marketing_agent.errors import ConfigError, OnboardingError
from marketing_agent.knowledge import NO_CLAIMS, load_knowledge
from marketing_agent.onboarding.agent import PLAN_MONTHS, slug, unique
from marketing_agent.onboarding.models import (
    MarketingPlan,
    ModelChoice,
    OnboardingState,
    PlannedChannel,
    ProductProfile,
    RetentionProgram,
    RetentionStrategy,
)
from marketing_agent.onboarding.store import OnboardingStore, env_values, set_env_values
from marketing_agent.retention import BUTTON_CHANNELS, DIRECT_CHANNELS, load_retention
from marketing_agent.season import load_season

# The agents' replies are shorter than the interview's, but a reasoning model still needs minutes for some.
PROJECT_TIMEOUT_SECONDS = 600
BUDGET_KINDS = ("social_post", "email_campaign", "outreach")
_IMPACT = {"high": 0, "medium": 1, "low": 2}
_CATEGORY = {"access": 0, "legal": 1, "people": 2, "data": 3, "content": 4}
_BUDGET_WORDS = {"social_post": "social posts", "email_campaign": "emails", "outreach": "outreach drafts"}
_LEVERS = {"message": "a message", "product": "the product itself", "nothing": "nothing needed"}


@dataclass
class ChecklistItem:
    what: str
    why: str
    impact: str
    category: str
    done: bool = False


@dataclass
class ProjectDraft:
    files: dict[str, str]
    copies: dict[str, Path] = field(default_factory=dict)
    checklist: list[ChecklistItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    channels: dict[str, dict[str, Any]] = field(default_factory=dict)

    def paths(self) -> list[str]:
        return sorted([*self.files, *self.copies])


def _q(value: str) -> str:
    """A YAML scalar: JSON strings are valid YAML, and quoting keeps every value a string."""
    return json.dumps(value, ensure_ascii=False)


def _oneline(value: str) -> str:
    return " ".join(value.split())


# --------------------------------------------------------------------------- channels and season


@dataclass
class _Channels:
    configured: dict[str, dict[str, Any]]
    names: dict[str, str]
    elsewhere: list[PlannedChannel]


def _channels(plan: MarketingPlan, profile: ProductProfile, warnings: list[str]) -> _Channels:
    audiences = {a.key: a for a in profile.audiences}
    configured: dict[str, dict[str, Any]] = {}
    names: dict[str, str] = {}
    elsewhere: list[PlannedChannel] = []
    taken = set(RESERVED_CHANNELS)
    for channel in plan.channels:
        if channel.kind not in ("social", "email"):
            elsewhere.append(channel)
            continue
        name = unique(slug(channel.name or channel.network, fallback="channel", sep="-"), taken, sep="-")
        names[channel.name] = names[channel.name.lower()] = names[name] = name
        description = _oneline(channel.why)[:300]
        if channel.kind == "social":
            network = slug(channel.network or channel.name, fallback="generic", sep="-")
            settings: dict[str, Any] = {"network": network}
            if network in NETWORK_MAX_LENGTH:
                settings["max_length"] = NETWORK_MAX_LENGTH[network]
            configured[name] = {
                "kind": "social",
                "type": "console",
                "description": description,
                "settings": settings,
            }
            continue
        lists: dict[str, Any] = {}
        for key in channel.audiences:
            audience = audiences.get(slug(key, fallback="audience"))
            if audience is None:
                warnings.append(f"email channel {name}: audience {key!r} is not in the profile, left out")
            elif audience.minors:
                warnings.append(
                    f"email channel {name}: audience {audience.key} includes children under 16 and gets no "
                    "marketing email; reach them through teachers, parents or schools"
                )
            else:
                lists[audience.key] = {
                    "description": _oneline(
                        f"{audience.name}: {audience.who}" if audience.who else audience.name
                    ),
                    "basis": "consent",
                }
        if not lists:
            warnings.append(f"email channel {name} has no audience it may mail; add one to config.yaml first")
        configured[name] = {
            "kind": "email",
            "type": "console",
            "description": description,
            "audiences": lists,
        }
    return _Channels(configured, names, elsewhere)


def _season(
    plan: MarketingPlan, profile: ProductProfile, channels: _Channels, warnings: list[str]
) -> dict[str, Any]:
    elsewhere = {c.name for c in channels.elsewhere} | {c.name.lower() for c in channels.elsewhere}

    def resolve(name: str, owner: str) -> str | None:
        found = channels.names.get(name) or channels.names.get(name.lower())
        if found is None and name not in elsewhere:
            warnings.append(f"{owner}: unknown channel {name!r} left out")
        return found

    phases: list[dict[str, Any]] = []
    for phase in sorted(plan.phases, key=lambda p: (p.start, p.end, p.name)):
        if phase.end < phase.start:
            warnings.append(f"phase {phase.name!r} ends before it starts, left out")
            continue
        names: list[str] = []
        for channel in phase.channels:
            found = resolve(channel, f"phase {phase.name!r}")
            if found and found not in names:
                names.append(found)
        budget: dict[str, int] = {}
        for kind, count in phase.weekly_budget.items():
            if kind not in BUDGET_KINDS:
                warnings.append(f"phase {phase.name!r}: budget kind {kind!r} left out")
            elif count > 0:
                budget[kind] = int(count)
        if phases and phase.start <= phases[-1]["end"]:
            warnings.append(f"phases {phases[-1]['name']!r} and {phase.name!r} overlap; the first one wins")
        phases.append(
            {
                "name": phase.name,
                "start": phase.start,
                "end": phase.end,
                "goal": _oneline(phase.goal),
                "why": _oneline(phase.why),
                "channels": names,
                "weekly_budget": budget,
            }
        )

    moments: list[dict[str, Any]] = []
    taken: set[str] = set()
    for moment in sorted(plan.moments, key=lambda m: (m.date, m.time, m.id)):
        label = f"moment {moment.title!r} on {moment.date}"
        names = []
        for channel in moment.channels:
            found = resolve(channel, label)
            if found and found not in names:
                names.append(found)
        audience = slug(moment.audience, fallback="audience") if moment.audience else None
        for name in [n for n in names if channels.configured[n]["kind"] == "email"]:
            lists = channels.configured[name]["audiences"]
            if audience is None and len(lists) == 1:
                audience = next(iter(lists))
            if audience not in lists:
                names.remove(name)
                warnings.append(f"{label}: email channel {name} left out (it needs one of its audiences)")
        if not names:
            warnings.append(f"{label}: no usable channel, left out")
            continue
        try:
            at = dt.time.fromisoformat(moment.time.strip())
        except ValueError:
            at = dt.time(9, 0)
            warnings.append(f"{label}: time {moment.time!r} is not HH:MM, set to 09:00")
        entry: dict[str, Any] = {
            "id": unique(slug(moment.id or moment.title, fallback="moment", sep="-"), taken, sep="-"),
            "date": moment.date,
            "time": f"{at:%H:%M}",
            "title": _oneline(moment.title),
            "brief": _oneline(moment.brief or moment.title),
            "why": _oneline(moment.why),
            "channels": names,
        }
        if audience and any(channels.configured[n]["kind"] == "email" for n in names):
            entry["audience"] = audience
        if moment.cta_link:
            if moment.cta_link in profile.links or moment.cta_link.startswith("https://"):
                entry["cta_link"] = moment.cta_link
            else:
                warnings.append(f"{label}: link {moment.cta_link!r} is not in the profile, left out")
        moments.append(entry)
    campaign = slug(profile.name, fallback="campaign", sep="-")
    return {"campaign": campaign, "phases": phases, "moments": moments, "triggers": []}


# --------------------------------------------------------------------------- config.yaml


def llm_block(choice: ModelChoice) -> dict[str, Any]:
    if choice.provider == "offline":
        return {"type": "fake"}
    block: dict[str, Any] = {
        "type": choice.provider,
        "model": choice.model,
        "max_tokens": choice.max_tokens,
        "timeout_seconds": PROJECT_TIMEOUT_SECONDS,
    }
    if choice.base_url:
        block["base_url"] = choice.base_url
    if choice.key_variable:
        block["api_key"] = "${" + choice.key_variable + "}"
    return block


def _link_domains(profile: ProductProfile) -> list[str]:
    org = profile.organization
    urls = [*profile.links.values(), org.website, org.imprint_url, org.privacy_url]
    hosts = {(urlsplit(u).hostname or "").lower().removeprefix("www.") for u in urls if u.startswith("http")}
    return sorted(h for h in hosts if h)


def _config(
    state: OnboardingState,
    profile: ProductProfile,
    configured: dict[str, dict[str, Any]],
    product_channel: str | None,
) -> str:
    assert state.model is not None
    languages = profile.languages or ["en"]
    caps: list[dict[str, Any]] = []
    for name, channel in configured.items():
        if channel["kind"] == "social":
            caps.append({"channel": name, "kind": "social_post", "max_items": 1, "per_days": 1})
        else:
            caps.append({"channel": name, "kind": "email_campaign", "max_items": 2, "per_days": 7})
    config: dict[str, Any] = {
        "project": {
            "name": profile.name or "My product",
            "timezone": profile.timezone or "UTC",
            "languages": languages,
            "public_base_url": "http://localhost:8765",
            "secret_key": "${MA_SECRET_KEY}",
            "data_dir": "./data",
            "horizon_days": 14,
        },
        "database": {"url": "sqlite:///./data/marketing-agent.db"},
        "knowledge": {"path": "./knowledge"},
        "season": {"path": "./season.yaml"},
        "retention": {"path": "./retention.yaml"},
        "llm": {"default": "main", "providers": {"main": llm_block(state.model)}},
        "channels": configured,
        "approvals": {"notifiers": {"log": {"type": "console"}}},
        "auth": {"mode": "none"},
        "policy": {
            "autonomy": {
                "email_campaign": "one_tap",
                "social_post": "one_tap",
                "outreach": "draft_only",
                "report": "auto",
                "retention_message": "one_tap",
            },
            "caps": caps,
            "audience_cooldown_days": 7,
            "quiet_hours": {"start": "21:00", "end": "07:00"},
        },
        "checks": {"allowed_link_domains": _link_domains(profile), "verify_links": True},
        "utm": {"enabled": True},
        "brand": _brand(state, profile),
    }
    if product_channel:
        config["channels"] = {
            **configured,
            product_channel: {
                "kind": "product",
                "type": "console",
                "description": "Hands approved retention message templates to the product "
                "(docs/retention.md)",
            },
        }
    header = (
        "# Drafted by marketing-agent onboarding. See docs/configuration.md for every option.\n"
        "# Channels use the console adapter: posts and emails go to ./data/outbox until you connect real\n"
        "# accounts (docs/adapters.md). auth mode none only works while the dashboard listens on localhost;\n"
        "# read docs/security.md before giving anyone else access.\n\n"
    )
    return header + yaml.safe_dump(config, sort_keys=False, allow_unicode=True, width=110)


def _brand(state: OnboardingState, profile: ProductProfile) -> dict[str, Any]:
    """How emails look: the kit's first colour is the main one, its first font the font, its logo URL the
    logo. Without a kit, a neutral design with the product's name at the top."""
    kit = state.brand
    brand: dict[str, Any] = {"name": profile.name or "My product"}
    if kit.logo_url:
        brand["logo_url"] = kit.logo_url
    if kit.colors:
        brand["color"] = kit.colors[0]
    font = next((f for f in kit.fonts if re.fullmatch(r"[\w .\-]+", f)), None)
    if font:
        brand["font"] = font
    return brand


# --------------------------------------------------------------------------- knowledge base


def _known_links(profile: ProductProfile) -> dict[str, str]:
    """facts.yaml's links: the profile's, and the website as home."""
    links = dict(profile.links)
    website = profile.organization.website
    if website.startswith(("https://", "http://")) and website not in links.values():
        links.setdefault("home", website)
    return links


def _facts(profile: ProductProfile, today: dt.date) -> str:
    org = profile.organization
    links = _known_links(profile)
    lines = [
        f"# Drafted during onboarding on {today.isoformat()}. Agents treat this file as the truth:",
        "# check every line, delete what is wrong and fill in what is missing.",
        "",
        "organization:",
        f"  name: {_q(org.name or profile.name or 'fill in')}",
    ]
    for key, why in (
        ("imprint_url", "the imprint page; emails need it"),
        ("privacy_url", "the privacy page; emails need it"),
        ("contact_email", "where replies go"),
        ("address", "postal address for the email footer"),
    ):
        value = getattr(org, key)
        lines.append(f"  {key}: {_q(value)}" if value else f"  {key}: null  # fill in: {why}")
    audience = "; ".join(a.name for a in profile.audiences)
    lines += [
        "",
        "program:",
        f"  name: {_q(profile.name or 'fill in')}",
        f"  description: {_q(_oneline(profile.description or profile.one_liner))}",
        f"  audience: {_q(audience)}",
        "",
    ]
    lines += ["links:", *(f"  {k}: {_q(v)}" for k, v in sorted(links.items()))] if links else ["links: {}"]
    lines.append("")
    if profile.dates:
        lines.append("dates:")
        for fact in sorted(profile.dates, key=lambda d: (d.date, d.key)):
            note = _oneline(f"{fact.what} ({fact.source})" if fact.source else fact.what)
            lines.append(f"  {fact.key}: {fact.date.isoformat()}" + (f"  # {note}" if note else ""))
    else:
        lines.append("dates: {}")
    lines.append("")
    if profile.facts:
        lines.append("facts:")
        for item in profile.facts:
            source = f"  # {_oneline(item.source)}" if item.source else ""
            lines.append(f"  - {_q(_oneline(item.text))}{source}")
    else:
        lines.append("facts: []")
    lines += ["", f"hashtags: {json.dumps(profile.hashtags, ensure_ascii=False)}", ""]
    return "\n".join(lines)


def _bullets(values: list[str]) -> str:
    return "\n".join(f"- {_oneline(v)}" for v in values) if values else "- (none yet)"


def _product_doc(profile: ProductProfile) -> str:
    parts = [f"# {profile.name or 'The product'}", ""]
    if profile.one_liner:
        parts += [profile.one_liner, ""]
    if profile.description:
        parts += [profile.description, ""]
    parts += ["## How people find it and join", "", profile.journey or "(not described yet)", ""]
    usage = profile.usage
    rows = [
        ("What they get", usage.value),
        ("When they first get it", usage.first_value),
        ("How often they come back", usage.rhythm),
        ("For how long", usage.lifespan),
        ("What the organisation needs from them", usage.success),
        ("Where they stop", usage.drop_off),
        ("How the product reaches them", "; ".join(usage.channels)),
    ]
    parts += ["## How people use it", ""]
    parts += [f"- {label}: {_oneline(value)}" for label, value in rows if value] or ["- (not described yet)"]
    parts.append("")
    sent = []
    for message in usage.sends_already:
        detail = ", ".join(x for x in (f"to {message.to}" if message.to else "", message.channel) if x)
        sent.append(f"{message.what} ({detail})" if detail else message.what)
    parts += ["## What the product already sends", "", _bullets(sent), ""]
    events = [f"{e.name}: {e.details}" if e.details else e.name for e in usage.events]
    parts += ["## What the product records about each user", "", _bullets(events), ""]
    parts += ["## Data the team has or can export", "", _bullets(profile.data_available), ""]
    parts += ["## Goals", "", _bullets(profile.goals), ""]
    return "\n".join(parts)


def _audiences_doc(profile: ProductProfile) -> str:
    parts = ["# Audiences", ""]
    for audience in profile.audiences:
        parts += [f"## {audience.name} (`{audience.key}`)", ""]
        rows = [
            ("Who", audience.who),
            ("Role in adoption", audience.role),
            ("Cares about", "; ".join(audience.cares_about)),
            ("What the product means to them", audience.message),
            ("Where to reach them", "; ".join(audience.reach)),
            ("Once they use the product", audience.contact),
            ("Notes", audience.notes),
        ]
        parts += [f"- {label}: {_oneline(value)}" for label, value in rows if value]
        if audience.minors:
            parts.append(
                "- Includes children under 16: reach them through teachers, parents or schools, never by "
                "marketing email."
            )
        parts.append("")
    if not profile.audiences:
        parts += ["(none described yet)", ""]
    return "\n".join(parts)


def _strategy_doc(plan: MarketingPlan, season: dict[str, Any], channels: _Channels, today: dt.date) -> str:
    parts = [
        "# Marketing plan",
        "",
        f"Drafted during onboarding on {today.isoformat()} for the next {PLAN_MONTHS} months.",
        "",
        plan.strategy or "(no strategy text)",
        "",
        "## Channels",
        "",
    ]
    for channel in plan.channels:
        name = channels.names.get(channel.name, channel.name)
        parts.append(f"### {name} ({channel.kind}{', ' + channel.network if channel.network else ''})")
        parts.append("")
        if channel.audiences:
            parts.append(f"Audiences: {', '.join(channel.audiences)}")
        if channel.cadence:
            parts.append(f"Cadence: {_oneline(channel.cadence)}")
        if channel.why:
            parts.append(f"Why: {_oneline(channel.why)}")
        if channel.kind not in ("social", "email"):
            parts.append(
                "Not a channel in config.yaml: the planner drafts outreach for it (always draft only), "
                "and a person sends it."
            )
        parts.append("")
    parts += ["## Phases", ""]
    for phase in season["phases"]:
        budget = ", ".join(f"{n} {_BUDGET_WORDS[k]}" for k, n in phase["weekly_budget"].items()) or "nothing"
        parts += [
            f"### {phase['name']}: {phase['start']} to {phase['end']}",
            "",
            f"Goal: {phase['goal']}",
            f"Why: {phase['why']}",
            f"Channels: {', '.join(phase['channels']) or 'none'}. Each week: {budget}.",
            "",
        ]
    parts += ["## Dated moments", ""]
    for moment in season["moments"]:
        why = f" Why: {moment['why']}" if moment["why"] else ""
        parts.append(
            f"- {moment['date']} {moment['time']}, {moment['title']} ({', '.join(moment['channels'])}).{why}"
        )
    if not season["moments"]:
        parts.append("- (none)")
    parts += ["", "## How success is measured", ""]
    for metric in plan.metrics:
        target = f" Target: {metric.target}." if metric.target else ""
        parts.append(f"- {metric.name}: {_oneline(metric.how)}.{target}")
    if not plan.metrics:
        parts.append("- (none yet)")
    parts += ["", "Keeping the people who already use the product: see retention.md.", ""]
    return "\n".join(parts)


# --------------------------------------------------------------------------- retention


def _programs(
    strategy: RetentionStrategy, profile: ProductProfile, warnings: list[str]
) -> list[RetentionProgram]:
    """The programs that may run: for an audience of the profile, and never by email, push or SMS to
    children under 16."""
    audiences = {a.key: a for a in profile.audiences}
    usable = []
    for program in strategy.programs:
        label = f"retention program '{program.name}'"
        audience = audiences.get(program.audience)
        if audience is None:
            warnings.append(f"{label}: audience '{program.audience}' is not in the profile, left out")
            continue
        if audience.minors and program.channel in DIRECT_CHANNELS:
            warnings.append(
                f"{label}: {program.channel} to {audience.key}, an audience with children under 16, left out"
            )
            continue
        if not program.messages:
            warnings.append(f"{label}: no messages, left out")
            continue
        links = _known_links(profile)
        key = program.link.strip()
        if key and key not in links:  # the model may give the address instead of its key
            key = next((k for k, url in links.items() if url.rstrip("/") == key.rstrip("/")), "")
            if not key:
                warnings.append(f"{label}: link '{program.link}' is not among the known links; no button")
        if program.channel == "push":
            key = ""  # a push notification opens the product
        elif not key and program.channel in BUTTON_CHANNELS:
            warnings.append(f"{label}: no known link for its button; the checklist says what to add")
        usable.append(program.model_copy(update={"link": key}))
    return sorted(usable, key=lambda p: p.priority)


def _unrecorded(program: RetentionProgram, profile: ProductProfile) -> list[str]:
    known = {slug(e.name) for e in profile.usage.events}
    return [e for e in program.events if slug(e) not in known]


def _retention_file(
    programs: list[RetentionProgram], profile: ProductProfile, product_channel: str | None, today: dt.date
) -> str:
    """retention.yaml: the programs as the planner reads them. Each message becomes a template that a person
    approves before the product channel hands it to the product."""
    ids: set[str] = set()
    entries: list[dict[str, Any]] = []
    for program in programs:
        message_ids: set[str] = set()
        names: set[str] = set()
        entries.append(
            {
                "id": unique(slug(program.name, fallback="program", sep="-", max_len=50), ids, sep="-"),
                "name": _oneline(program.name),
                "active": True,
                "audience": program.audience,
                "channel": program.channel,
                "cta_link": program.link,
                "stage": _oneline(program.stage),
                "need": _oneline(program.need),
                "trigger": _oneline(program.trigger),
                "events": program.events,
                "limits": _oneline(program.limits),
                "consent": _oneline(program.consent),
                "hypothesis": _oneline(program.hypothesis),
                "metric": _oneline(program.metric),
                "holdout_percent": program.holdout_percent,
                "variables": [
                    {
                        "name": unique(v.name, names),
                        "means": _oneline(v.means),
                        "example": _oneline(v.example),
                    }
                    for v in program.variables
                ],
                "messages": [
                    {
                        "id": unique(
                            slug(m.when or f"message {n}", fallback="message", sep="-", max_len=40),
                            message_ids,
                            sep="-",
                        ),
                        "when": _oneline(m.when),
                        "says": _oneline(m.says),
                    }
                    for n, m in enumerate(program.messages, 1)
                ],
            }
        )
    optional = (
        "cta_link",
        "stage",
        "need",
        "events",
        "limits",
        "consent",
        "hypothesis",
        "metric",
        "variables",
    )
    entries = [{k: v for k, v in e.items() if v or k not in optional} for e in entries]
    data: dict[str, Any] = {
        "hand_off": product_channel,
        "audiences": {
            a.key: {"name": a.name, "minors": a.minors, "description": _oneline(a.contact)}
            for a in profile.audiences
        },
        "programs": entries,
    }
    header = (
        f"# Drafted during onboarding on {today.isoformat()} from the retention strategy\n"
        "# (knowledge/docs/retention.md). Each message of an active program becomes a template that the\n"
        "# writer drafts and a person approves; the product channel then hands it to the product, which\n"
        "# sends it.\n"
        "# Change a program and its templates are drafted again; set active: false to stop new drafts.\n"
        "# docs/retention.md explains every field.\n\n"
    )
    return header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110)


def _comparison(program: RetentionProgram) -> str:
    if not program.holdout_percent:
        return "none, so its effect cannot be measured"
    return f"{program.holdout_percent}% of the people it is meant for get nothing, to compare against"


def _retention_doc(
    strategy: RetentionStrategy, programs: list[RetentionProgram], profile: ProductProfile, today: dt.date
) -> str:
    parts = [
        f"# Keeping the people who use {profile.name or 'the product'}",
        "",
        f"Drafted during onboarding on {today.isoformat()}. Programs run in the product: it sends their "
        "messages to the people who qualify, leaves out the comparison group, and reports the numbers for "
        "both groups.",
        "",
        strategy.retained.strip() or "(what keeping someone means is not described yet)",
        "",
        "## Stages",
        "",
    ]
    for stage in strategy.stages:
        parts += [f"### {_oneline(stage.audience)}: {_oneline(stage.stage)}", ""]
        rows = [
            ("How to tell", stage.how_to_tell),
            ("What happens", stage.what_happens),
            ("Where the fix lies", _LEVERS.get(stage.lever, stage.lever)),
            ("Why", stage.why),
        ]
        parts += [f"- {label}: {_oneline(value)}" for label, value in rows if value]
        parts.append("")
    if not strategy.stages:
        parts += ["(none described yet)", ""]
    parts += ["## Programs", ""]
    for n, program in enumerate(programs, 1):
        parts += [f"### {n}. {_oneline(program.name)} ({program.audience}, {_oneline(program.channel)})", ""]
        unrecorded = _unrecorded(program, profile)
        events = ", ".join(program.events) or "none"
        if unrecorded:
            events += f" (not recorded yet: {', '.join(unrecorded)})"
        messages = "; ".join(
            f"{_oneline(m.when)}: {_oneline(m.says)}" if m.when else _oneline(m.says)
            for m in program.messages
        )
        variables = ", ".join(f"{v.name} ({_oneline(v.means)})" for v in program.variables)
        rows = [
            ("Stage", program.stage),
            ("What they need", program.need),
            ("When", program.trigger),
            ("Events", events),
            ("Messages", messages),
            ("Filled in per person", variables),
            ("Limits", program.limits),
            ("Consent", program.consent),
            ("Hypothesis", program.hypothesis),
            ("Measured by", program.metric),
            ("Comparison", _comparison(program)),
        ]
        parts += [f"- {label}: {_oneline(value)}" for label, value in rows if value]
        parts.append("")
    if not programs:
        parts += ["None for now: messages would not help yet (see below).", ""]
    parts += ["## Messages we decided against", ""]
    parts += [f"- {_oneline(r.message)}: {_oneline(r.why)}" for r in strategy.not_sending] or ["- (none)"]
    parts += ["", "## For the product to fix", "", _bullets(strategy.product_changes), ""]
    parts += ["## What we do not know yet", "", _bullets(strategy.unknowns), ""]
    return "\n".join(parts)


def _brand_doc(state: OnboardingState) -> str:
    brand = state.brand
    parts = ["# Brand kit", ""]
    parts.append(f"Colours: {', '.join(brand.colors) or '(not given)'}")
    parts.append(f"Fonts: {', '.join(brand.fonts) or '(not given)'}")
    if brand.files:
        parts.append(f"Files in knowledge/brand/: {', '.join(brand.files)}")
    if brand.notes:
        parts += ["", "## Guidelines", "", brand.notes.strip()]
    parts.append("")
    return "\n".join(parts)


# --------------------------------------------------------------------------- needs


def checklist(
    state: OnboardingState,
    profile: ProductProfile,
    plan: MarketingPlan,
    channels: _Channels,
    programs: list[RetentionProgram],
    product_channel: str | None = None,
) -> list[ChecklistItem]:
    assert state.model is not None
    items = [
        ChecklistItem(
            "Access to a language model",
            "Agents plan, write and check with it; the offline model only produces placeholders.",
            "high",
            "access",
            done=state.model.provider != "offline",
        )
    ]
    for name, conf in channels.configured.items():
        if conf["kind"] == "social":
            network = conf["settings"]["network"]
            items.append(
                ChecklistItem(
                    f"Access to {network} for the channel {name}",
                    "Until then its posts go to ./data/outbox instead of being published (docs/adapters.md).",
                    "high",
                    "access",
                )
            )
            if network == "instagram":
                items.append(
                    ChecklistItem(
                        "Photos or images for Instagram",
                        "Instagram posts need an image; agents reuse those listed in knowledge/assets.yaml.",
                        "high",
                        "content",
                    )
                )
            continue
        items.append(
            ChecklistItem(
                f"An email provider account for {name}",
                "Until then its campaigns go to ./data/outbox as .eml files.",
                "high",
                "access",
            )
        )
        for audience in conf["audiences"]:
            items.append(
                ChecklistItem(
                    f"The {audience} list for {name}, with a consent record for every address",
                    "Campaigns go only to people who opted in; the provider's list or the contacts import "
                    "must carry their consent.",
                    "high",
                    "legal",
                )
            )
    org = profile.organization
    missing = [
        label
        for key, label in (
            ("imprint_url", "imprint page"),
            ("privacy_url", "privacy page"),
            ("contact_email", "contact email"),
            ("address", "postal address"),
        )
        if not getattr(org, key)
    ]
    items.append(
        ChecklistItem(
            "Legal details in knowledge/facts.yaml" + (f": {', '.join(missing)}" if missing else ""),
            "Email footers need the imprint, privacy page, contact and postal address.",
            "high",
            "legal",
            done=not missing,
        )
    )
    items.append(
        ChecklistItem(
            "Who approves posts and emails, and on which days",
            "Everything waits for a person's approval; approvals.rota sends each day's items to the right "
            "one.",
            "high",
            "people",
        )
    )
    items.append(
        ChecklistItem(
            "Sign-ups per day by UTM tag, from the product (a database view, a URL or a CSV file)",
            "Without it the reports count posts but cannot tell which channel, post or email brings people "
            "(docs/measurement.md says what to export).",
            "high",
            "data",
        )
    )
    if product_channel:
        items.append(
            ChecklistItem(
                f"A way for the product to receive approved message templates ({product_channel})",
                "A webhook in the product, or a folder it reads (docs/retention.md). Until then approved "
                "templates go to ./data/outbox and no retention message reaches anyone.",
                "high",
                "access",
            )
        )
    for program in programs:
        unrecorded = _unrecorded(program, profile)
        runs_on = ", ".join(program.events) or "a date"
        if unrecorded:
            runs_on += f"; the product does not record {', '.join(unrecorded)} yet"
        consent = f" ({_oneline(program.consent)})" if program.consent else ""
        channel = program.channel.replace("_", "-")
        metric = _oneline(program.metric) or "the result"
        fills = (
            f" It fills in {', '.join(v.name for v in program.variables)} for each person."
            if program.variables
            else ""
        )
        if not program.link and program.channel in BUTTON_CHANNELS:
            fills += (
                " Its messages have no button yet: add the page where people do what they ask to "
                "facts.yaml links and name it as cta_link in retention.yaml."
            )
        if program.holdout_percent:
            reports = (
                f"leaves out {program.holdout_percent}% of them as a comparison group, and reports {metric} "
                "for both groups"
            )
        else:
            reports = f"and reports {metric}; without a comparison group its effect cannot be measured"
        items.append(
            ChecklistItem(
                f"The product runs the retention program '{_oneline(program.name)}'",
                f"It runs on {runs_on}. The product sends the approved templates ({channel}) to "
                f"{program.audience}{consent}, {reports} (retention.yaml, docs/retention.md).{fills}",
                "high" if program.priority == 1 else "medium",
                "data",
            )
        )
    items.append(
        ChecklistItem(
            "A brand kit: logo, colours, fonts and guidelines",
            "Images and email designs follow it.",
            "medium",
            "content",
            done=bool(state.brand.provided),
        )
    )
    if channels.elsewhere:
        kinds = ", ".join(sorted({c.kind for c in channels.elsewhere}))
        items.append(
            ChecklistItem(
                f"Contacts for {kinds}: editors, schools, partners",
                "Outreach drafts need a person to send them to.",
                "medium",
                "people",
            )
        )
    items += [ChecklistItem(n.what, n.why, n.impact, n.category) for n in plan.needs]
    seen: set[str] = set()
    unique_items = []
    for item in items:
        key = slug(item.what)
        if key not in seen:
            seen.add(key)
            unique_items.append(item)
    unique_items.sort(key=lambda i: (i.done, _IMPACT.get(i.impact, 3), _CATEGORY.get(i.category, 9), i.what))
    return unique_items


def _next_steps(items: list[ChecklistItem], today: dt.date) -> str:
    parts = [
        "# What the marketing team needs from you",
        "",
        f"Drafted during onboarding on {today.isoformat()}. The higher the impact, the more of the plan "
        "depends on it.",
        "",
    ]
    for impact in ("high", "medium", "low"):
        group = [i for i in items if i.impact == impact]
        if group:
            parts += [f"## {impact.capitalize()} impact", ""]
            parts += [f"- [{'x' if i.done else ' '}] **{i.what}** ({i.category}). {i.why}" for i in group]
            parts.append("")
    parts += [
        "## Then",
        "",
        "1. Read knowledge/facts.yaml line by line; agents treat it as the truth.",
        "2. `marketing-agent -c config.yaml doctor` checks the setup.",
        "3. `marketing-agent -c config.yaml serve` starts the dashboard and the scheduled jobs.",
        "",
    ]
    return "\n".join(parts)


# --------------------------------------------------------------------------- rendering and writing


def render_project(state: OnboardingState, store: OnboardingStore, *, today: dt.date) -> ProjectDraft:
    if state.model is None or state.profile is None or state.plan is None or state.retention is None:
        raise OnboardingError("the interview, the plan and the retention strategy are not finished yet")
    profile, plan = state.profile, state.plan
    warnings: list[str] = []
    channels = _channels(plan, profile, warnings)
    season = _season(plan, profile, channels, warnings)
    programs = _programs(state.retention, profile, warnings)
    product_channel = (
        unique("product", set(channels.configured) | set(RESERVED_CHANNELS), sep="-") if programs else None
    )
    season_text = (
        f"# Drafted during onboarding on {today.isoformat()}. Phases, moments and their reasons are\n"
        "# explained in knowledge/docs/strategy.md. Adjust dates and budgets freely; see\n"
        "# docs/configuration.md.\n\n"
        + yaml.safe_dump(season, sort_keys=False, allow_unicode=True, width=110)
    )
    claims = "\n".join(f"- {_oneline(c)}" for c in profile.claims) or NO_CLAIMS
    faq = "\n\n".join(f"## {_oneline(e.question)}\n\n{e.answer.strip()}" for e in profile.faq) or "(none yet)"
    voice = profile.voice.strip() or "(Describe how the product speaks to each audience.)"
    files = {
        "config.yaml": _config(state, profile, channels.configured, product_channel),
        "season.yaml": season_text,
        "retention.yaml": _retention_file(programs, profile, product_channel, today),
        "knowledge/facts.yaml": _facts(profile, today),
        "knowledge/voice.md": f"# Voice\n\n{voice}\n",
        "knowledge/claims.md": "# Approved claims\n\nStatements agents may repeat. Delete any you would not "
        f"sign.\n\n{claims}\n",
        "knowledge/faq.md": f"# Questions people ask\n\n{faq}\n",
        "knowledge/docs/product.md": _product_doc(profile),
        "knowledge/docs/audiences.md": _audiences_doc(profile),
        "knowledge/docs/strategy.md": _strategy_doc(plan, season, channels, today),
        "knowledge/docs/retention.md": _retention_doc(state.retention, programs, profile, today),
    }
    copies: dict[str, Path] = {}
    if state.brand.provided:
        files["knowledge/docs/brand.md"] = _brand_doc(state)
        for name in state.brand.files:
            source = store.brand / name
            if source.is_file():
                copies[f"knowledge/brand/{name}"] = source
            else:
                warnings.append(f"brand file {name} is missing from {store.brand}")
    items = checklist(state, profile, plan, channels, programs, product_channel)
    files["NEXT-STEPS.md"] = _next_steps(items, today)
    return ProjectDraft(
        files=dict(sorted(files.items())),
        copies=dict(sorted(copies.items())),
        checklist=items,
        warnings=warnings,
        channels=channels.configured,
    )


def _write(root: Path, draft: ProjectDraft) -> None:
    for rel, text in draft.files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    for rel, source in draft.copies.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def validate(draft: ProjectDraft, store: OnboardingStore, choice: ModelChoice) -> None:
    """Load the drafted project the way ``serve`` does; raise if any part of it would not load."""
    staging = store.dir / "staging"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        _write(staging, draft)
        env = {"MA_SECRET_KEY": "x" * 32}
        if choice.key_variable:
            env[choice.key_variable] = "placeholder"
        cfg = load_config(staging / "config.yaml", env=env)
        load_knowledge(cfg.knowledge_dir)
        load_season(cfg.season_file, channels=set(cfg.outbound_channels()))
        load_retention(
            cfg.retention_file,
            languages=cfg.project.languages,
            channels={name: conf.kind for name, conf in cfg.enabled_channels().items()},
        )
    except ConfigError as exc:
        raise OnboardingError(f"the drafted project would not load: {exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def existing(draft: ProjectDraft, root: Path) -> list[str]:
    return [p for p in draft.paths() if (root / p).exists()]


def create_project(
    state: OnboardingState, store: OnboardingStore, *, today: dt.date, overwrite: bool = False
) -> list[str]:
    """Validate the draft, then write it into the project folder. Returns the paths written."""
    draft = render_project(state, store, today=today)
    assert state.model is not None
    validate(draft, store, state.model)
    conflicts = existing(draft, store.root)
    if conflicts and not overwrite:
        raise OnboardingError(
            f"these files exist already: {', '.join(conflicts)}. Allow replacing them, or move them first."
        )
    _write(store.root, draft)
    if not env_values(store.env_file).get("MA_SECRET_KEY"):
        set_env_values(store.env_file, {"MA_SECRET_KEY": secrets.token_urlsafe(32)})
    return [*draft.paths(), ".env"]
