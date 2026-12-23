"""Turn the onboarding result into a project: config, knowledge base, season plan, retention programs and
strategy, and a checklist of needs.

The files are the ones people otherwise write by hand (docs/configuration.md). They are rendered into a
staging folder and loaded exactly as ``serve`` loads them before anything is copied into the project. Every
channel starts with the ``console`` adapter: nothing is posted or sent until someone connects a real account.
"""

from __future__ import annotations

import datetime as dt
import json
import secrets
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from marketing_agent.channels.base import NETWORK_MAX_LENGTH, NETWORKS_WITHOUT_LINKS
from marketing_agent.config import RESERVED_CHANNELS, CapRule, UTMConfig, load_config
from marketing_agent.errors import ConfigError, OnboardingError
from marketing_agent.knowledge import NO_CLAIMS, load_knowledge
from marketing_agent.languages import imprint_needed
from marketing_agent.measurement import metric_name
from marketing_agent.onboarding.agent import PLAN_MONTHS, slug, unique
from marketing_agent.onboarding.look import brand_settings
from marketing_agent.onboarding.models import (
    Audience,
    MarketingPlan,
    ModelChoice,
    OnboardingState,
    PlannedChannel,
    PlannedMoment,
    ProductProfile,
    RetentionProgram,
    RetentionStrategy,
)
from marketing_agent.onboarding.store import OnboardingStore, env_values, set_env_values
from marketing_agent.policy import emails_a_week
from marketing_agent.retention import BUTTON_CHANNELS, DIRECT_CHANNELS, load_retention
from marketing_agent.season import load_season
from marketing_agent.utm import add_utm
from marketing_agent.web.words import (
    PRODUCT_MESSAGES,
    count,
    full,
    join,
    per_week,
    places,
    rhythm,
    sentence,
)

# The agents' replies are shorter than the interview's, but a reasoning model still needs minutes for some.
PROJECT_TIMEOUT_SECONDS = 600
DEFAULT_BASE_URL = "http://localhost:8765"
BUDGET_KINDS = ("social_post", "email_campaign", "outreach")
ONE_LIST = "subscribers"  # an email channel's list when its audiences do not have one each
DAYS_APART = 14  # between two emails to the same people, when the plan does not say
_IMPACT = {"high": 0, "medium": 1, "low": 2}
_CATEGORY = {"access": 0, "legal": 1, "people": 2, "data": 3, "content": 4}
_LEVERS = {"message": "a message", "product": "the product itself", "nothing": "nothing needed"}
_DIRECT_WORDS = {"email": "email", "push": "push notification", "sms": "SMS"}


@dataclass
class ChecklistItem:
    what: str
    why: str
    impact: str
    category: str
    done: bool = False
    page: str = ""  # the page of the interview where it can be given


@dataclass
class ProjectDraft:
    files: dict[str, str]
    copies: dict[str, Path] = field(default_factory=dict)
    checklist: list[ChecklistItem] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # what was left out or changed so that it works

    def paths(self) -> list[str]:
        return sorted([*self.files, *self.copies])


def _q(value: str) -> str:
    """A YAML scalar: JSON strings are valid YAML, and quoting keeps every value a string."""
    return json.dumps(value, ensure_ascii=False)


def _oneline(value: str) -> str:
    return " ".join(value.split())


def _named(value: str) -> str:
    return f"\u201c{_oneline(value)}\u201d"


# --------------------------------------------------------------------------- channels and season


@dataclass
class _Channels:
    configured: dict[str, dict[str, Any]]
    names: dict[str, str]
    elsewhere: list[PlannedChannel]
    days_apart: dict[str, int] = field(default_factory=dict)  # of the email channels

    def called(self, name: str) -> str:
        """The channel as people know it."""
        return places({n: c.get("settings", {}).get("network", "") for n, c in self.configured.items()})(name)

    def caps(self) -> list[CapRule]:
        """A post a day on each network, and on each mailing list the rhythm its readers signed up for."""
        rules = []
        for name, conf in self.configured.items():
            if apart := self.days_apart.get(name):
                emails = max(1, len(conf["audiences"]))
                rules.append(CapRule(channel=name, kind="email_campaign", max_items=emails, per_days=apart))
            else:
                rules.append(CapRule(channel=name, kind="social_post", max_items=1, per_days=1))
        return rules

    def by_hand(self) -> list[str]:
        """Networks no adapter posts to: the team writes, a person puts it up."""
        return [
            name
            for name, conf in self.configured.items()
            if conf["kind"] == "social" and conf["settings"]["network"] not in NETWORK_MAX_LENGTH
        ]


@dataclass
class SettledPlan:
    """The plan as the project will run it, and what had to be left out for that."""

    channels: _Channels
    season: dict[str, Any]
    notes: list[str]


def settle_plan(plan: MarketingPlan, profile: ProductProfile) -> SettledPlan:
    notes: list[str] = []
    channels = _channels(plan, profile, notes)
    season = _season(plan, profile, channels, notes)
    return SettledPlan(channels, season, notes)


def _channels(plan: MarketingPlan, profile: ProductProfile, notes: list[str]) -> _Channels:
    audiences = {a.key: a for a in profile.audiences}
    configured: dict[str, dict[str, Any]] = {}
    names: dict[str, str] = {}
    elsewhere: list[PlannedChannel] = []
    channels = _Channels(configured, names, elsewhere)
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
        readers: list[Audience] = []
        children = False
        for key in channel.audiences:
            audience = audiences.get(slug(key, fallback="audience"))
            if audience is None:
                notes.append(
                    f"{channels.called(name)} was also meant for {_named(key)}, an audience I do not know. "
                    "I left it out."
                )
            elif audience.minors:
                children = True
                notes.append(
                    f"{channels.called(name)} does not write to {audience.name}: some of them are under 16. "
                    "The adults around them pass it on. If only adults can sign up for it, say so under "
                    "Questions."
                )
            else:
                readers.append(audience)
        lists = _lists(readers, channels.called(name), separate=channel.separate_lists)
        if children and not readers:
            lists = {}
        if not lists:
            notes.append(f"{channels.called(name)} has nobody it may write to yet.")
        configured[name] = {
            "kind": "email",
            "type": "console",
            "description": description,
            "audiences": lists,
        }
        channels.days_apart[name] = channel.days_apart or DAYS_APART
    return channels


def _lists(readers: list[Audience], called: str, *, separate: bool) -> dict[str, dict[str, str]]:
    """A channel's mailing lists. Most teams have one, and everyone on it gets everything."""
    if separate:
        who = {a.key: f"{a.name}: {a.who}" if a.who else a.name for a in readers}
    else:
        names = f": {join([a.name for a in readers])}" if readers else ""
        who = {ONE_LIST: f"Everyone who signed up for {called}{names}"}
    return {key: {"description": _oneline(text), "basis": "consent"} for key, text in who.items()}


def _within(budget: dict[str, int], most: int | None) -> dict[str, int]:
    """A weekly budget cut to what the team can read. Personal emails give way first, because a person also
    picks who gets them and sends them, then posts; the last of each kind goes at the very end."""
    budget = dict(budget)
    for kind, least in (("outreach", 1), ("social_post", 1), ("outreach", 0), ("email_campaign", 0)):
        while most and sum(budget.values()) > most and budget.get(kind, 0) > least:
            budget[kind] -= 1
    return {kind: number for kind, number in budget.items() if number}


def _season(
    plan: MarketingPlan, profile: ProductProfile, channels: _Channels, notes: list[str]
) -> dict[str, Any]:
    elsewhere = {c.name for c in channels.elsewhere} | {c.name.lower() for c in channels.elsewhere}

    def resolve(name: str, owner: str) -> str | None:
        found = channels.names.get(name) or channels.names.get(name.lower())
        if found is None and name not in elsewhere:
            notes.append(
                f"{owner} names {_named(name)}, which is none of the plan's channels. I left that out."
            )
        return found

    phases: list[dict[str, Any]] = []
    for phase in sorted(plan.phases, key=lambda p: (p.start, p.end, p.name)):
        if phase.end < phase.start:
            notes.append(f"{_named(phase.name)} ends before it starts. I left it out.")
            continue
        names: list[str] = []
        for channel in phase.channels:
            found = resolve(channel, _named(phase.name))
            if found and found not in names:
                names.append(found)
        budget: dict[str, int] = {}
        for kind, number in phase.weekly_budget.items():
            if kind not in BUDGET_KINDS:
                notes.append(
                    f"{_named(phase.name)} plans {_named(kind)}, which your team cannot make. I left it out."
                )
            elif number > 0:
                budget[kind] = int(number)
        wanted, budget = sum(budget.values()), _within(budget, plan.messages_a_week)
        if (left := sum(budget.values())) < wanted:
            notes.append(
                f"{_named(phase.name)} asked for {count(wanted, 'message')} a week. I cut it to {left}: "
                "one of you reads every message."
            )
        if phases and phase.start <= phases[-1]["end"]:
            notes.append(
                f"{_named(phases[-1]['name'])} and {_named(phase.name)} overlap. Until the first one ends, "
                "only that one counts."
            )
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
    last_email: dict[tuple[str, str | None], PlannedMoment] = {}
    taken: set[str] = set()
    for moment in sorted(plan.moments, key=lambda m: (m.date, m.time, m.id)):
        label = f"{_named(moment.title)} ({moment.date.day} {moment.date:%B})"
        names = []
        for channel in moment.channels:
            found = resolve(channel, label)
            if found and found not in names:
                names.append(found)
        audience = slug(moment.audience, fallback="audience") if moment.audience else None
        for name in [n for n in names if channels.configured[n]["kind"] == "email"]:
            lists = channels.configured[name]["audiences"]
            if ONE_LIST in lists or (audience is None and len(lists) == 1):
                audience = next(iter(lists))
            if audience not in lists:
                names.remove(name)
                notes.append(
                    f"{label} does not go out by {channels.called(name)}: it names no audience there."
                )
                continue
            earlier, apart = last_email.get((name, audience)), channels.days_apart[name]
            days = (moment.date - earlier.date).days if earlier else apart
            if earlier and days < apart * 3 / 4:  # a few days early do no harm
                names.remove(name)
                before = f"{count(days, 'day')} earlier" if days else "on the same day"
                notes.append(
                    f"{label} does not go out by {channels.called(name)}: {_named(earlier.title)} does, "
                    f"{before}, and people there get {rhythm(apart)}."
                )
            else:
                last_email[name, audience] = moment
        if not names:
            notes.append(f"{label} has no place to go out. I left it out.")
            continue
        try:
            at = dt.time.fromisoformat(moment.time.strip())
        except ValueError:
            at = dt.time(9, 0)
            notes.append(f"{label}: {_named(moment.time)} is not a time of day. I set 09:00.")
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
                notes.append(
                    f"{label} points to {_named(moment.cta_link)}, which is none of your pages. It goes "
                    "without a link."
                )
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
        "timeout_seconds": PROJECT_TIMEOUT_SECONDS,
    }
    if choice.provider != "claude_code":  # it settles the length of a reply itself
        block["max_tokens"] = choice.max_tokens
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
    channels: _Channels,
    product_channel: str | None,
    base_url: str,
) -> str:
    assert state.model is not None
    configured = channels.configured
    languages = profile.languages or ["en"]
    config: dict[str, Any] = {
        "project": {
            "name": profile.name or "My product",
            "timezone": profile.timezone or "UTC",
            "languages": languages,
            "public_base_url": base_url,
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
            "caps": [rule.model_dump() for rule in channels.caps()],
            "audience_cooldown_days": min(channels.days_apart.values(), default=DAYS_APART),
            "quiet_hours": {"start": "21:00", "end": "07:00"},
        },
        "checks": {"allowed_link_domains": _link_domains(profile), "verify_links": True},
        "utm": {"enabled": True},
        "signals": {"conversion_metric": _result_metric(profile)},
        "brand": brand_settings(state.brand, profile.name or "My product"),
    }
    if by_hand := channels.by_hand():
        config["policy"]["channel_autonomy"] = dict.fromkeys(by_hand, "draft_only")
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


def _result_metric(profile: ProductProfile) -> str:
    """The name under which the product exports what the team counts: orders, sign-ups, bookings."""
    name = slug(profile.result, fallback="signups")
    return "signups" if name == "sign_ups" else name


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
        ("imprint_url", "the legal notice; emails from Germany, Austria and Switzerland have to link to it"),
        ("privacy_url", "the privacy page, for the foot of every email"),
        ("contact_email", "where replies go"),
        ("address", "the postal address; every email has to show it"),
    ):
        value = getattr(org, key)
        lines.append(f"  {key}: {_q(value)}" if value else f"  {key}: null  # fill in: {why}")
    audience = "; ".join(a.name for a in profile.audiences)
    lines += [
        "",
        "product:",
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


def _rows(rows: list[tuple[str, str]]) -> list[str]:
    return [f"- {label}: {_oneline(value)}" for label, value in rows if value]


def _product_doc(profile: ProductProfile) -> str:
    """What texts for the public may draw on."""
    parts = [f"# {profile.name or 'The product'}", ""]
    if profile.one_liner:
        parts += [profile.one_liner, ""]
    if profile.description:
        parts += [profile.description, ""]
    parts += ["## How people find it and join", "", profile.journey or "(not described yet)", ""]
    rows = [("What they get", profile.usage.value), ("When they first get it", profile.usage.first_value)]
    parts += ["## What people get from it", "", *(_rows(rows) or ["- (not described yet)"]), ""]
    return "\n".join(parts)


def _business_doc(profile: ProductProfile) -> str:
    """What only the planner may know."""
    parts = [
        "# The business behind it",
        "",
        "For planning only. The planner reads this folder; the agents that write and check texts do not, and "
        "nothing in it is ever said in public.",
        "",
        "## Goals",
        "",
        _bullets(profile.goals),
        "",
        "## What only the team knows",
        "",
        _bullets(profile.internal),
        "",
    ]
    usage = profile.usage
    rows = [
        ("How often they come back", usage.rhythm),
        ("For how long", usage.lifespan),
        ("What the organisation needs from them", usage.success),
        ("Where they stop", usage.drop_off),
        ("How the product reaches them", "; ".join(usage.channels)),
    ]
    parts += ["## People who use it already", "", *(_rows(rows) or ["- (not described yet)"]), ""]
    parts += ["## How to reach each audience", ""]
    for audience in profile.audiences:
        rows = [
            ("Role in adoption", audience.role),
            ("Where to reach them", "; ".join(audience.reach)),
            ("Once they use the product", audience.contact),
            ("Notes", audience.notes),
        ]
        parts += [f"### {audience.name} (`{audience.key}`)", "", *_rows(rows), ""]
    if not profile.audiences:
        parts += ["(none described yet)", ""]
    sent = []
    for message in usage.sends_already:
        detail = ", ".join(x for x in (f"to {message.to}" if message.to else "", message.channel) if x)
        sent.append(f"{message.what} ({detail})" if detail else message.what)
    parts += ["## What the product already sends", "", _bullets(sent), ""]
    events = [f"{e.name}: {e.details}" if e.details else e.name for e in usage.events]
    parts += ["## What the product records about each user", "", _bullets(events), ""]
    parts += ["## Data the team has or can export", "", _bullets(profile.data_available), ""]
    parts += ["## Who says OK, and when", "", profile.approvals or "(not said yet)", ""]
    return "\n".join(parts)


def _audiences_doc(profile: ProductProfile) -> str:
    parts = ["# Audiences", ""]
    for audience in profile.audiences:
        parts += [f"## {audience.name} (`{audience.key}`)", ""]
        parts += _rows(
            [
                ("Who", audience.who),
                ("Cares about", "; ".join(audience.cares_about)),
                ("What the product means to them", audience.message),
            ]
        )
        if audience.minors:
            parts.append(
                "- Includes children under 16: reach them through the adults around them, never by marketing "
                "email."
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
        "## Themes",
        "",
        "The subjects posts and emails take turns with.",
        "",
    ]
    for theme in plan.themes:
        first = f" It could begin: {_named(theme.first_line)}" if theme.first_line else ""
        parts.append(f"- {full(_oneline(theme.name))} {full(_oneline(theme.why))}".rstrip() + first)
    if not plan.themes:
        parts.append("- (none yet)")
    parts += ["", "## Channels", ""]
    by_hand = channels.by_hand()
    for channel in plan.channels:
        name = channels.names.get(channel.name, channel.name)
        parts.append(f"### {name} ({channel.kind}{', ' + channel.network if channel.network else ''})")
        parts.append("")
        if channel.audiences:
            parts.append(f"Audiences: {', '.join(channel.audiences)}")
        if name in channels.days_apart:
            parts.append(f"Cadence: {rhythm(channels.days_apart[name])}")
        elif channel.cadence:
            parts.append(f"Cadence: {_oneline(channel.cadence)}")
        if channel.why:
            parts.append(f"Why: {_oneline(channel.why)}")
        if channel.kind not in ("social", "email"):
            parts.append(
                "Not a channel in config.yaml: the planner drafts outreach for it (always draft only), "
                "and a person sends it."
            )
        elif name in by_hand:
            parts.append("The team writes for it; a person puts it up by hand.")
        parts.append("")
    parts += ["## Phases", ""]
    for phase in season["phases"]:
        emails = emails_a_week(channels.caps(), channels.days_apart, phase["channels"])
        budget = sentence(per_week(phase["weekly_budget"], emails)) or "Nothing but the moments"
        parts += [
            f"### {phase['name']}: {phase['start']} to {phase['end']}",
            "",
            f"Goal: {phase['goal']}",
            f"Why: {phase['why']}",
            f"Channels: {', '.join(phase['channels']) or 'none'}. {budget}.",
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


def settle_programs(
    strategy: RetentionStrategy, profile: ProductProfile
) -> tuple[list[RetentionProgram], list[str]]:
    """The programs that may run, and what was left out: they need an audience of the profile, and children
    under 16 never get an email, a push notification or an SMS."""
    audiences = {a.key: a for a in profile.audiences}
    usable = []
    notes: list[str] = []
    for program in strategy.programs:
        label = _named(program.name)
        audience = audiences.get(program.audience)
        if audience is None:
            notes.append(
                f"{label} is for {_named(program.audience)}, an audience I do not know. I left it out."
            )
            continue
        if audience.minors and program.channel in DIRECT_CHANNELS:
            notes.append(
                f"{label} would reach {audience.name} by {_DIRECT_WORDS[program.channel]}, and some of them "
                "are under 16. I left it out."
            )
            continue
        if not program.messages:
            notes.append(f"{label} has no message. I left it out.")
            continue
        if program.channel == "email" and not program.events and not program.variables:
            notes.append(
                f"{label} would go to everyone on the same day, whatever they did. That is an email for the "
                "plan, not one your product sends. I left it out."
            )
            continue
        links = _known_links(profile)
        key = program.link.strip()
        if key and key not in links:  # the model may give the address instead of its key
            key = next((k for k, url in links.items() if url.rstrip("/") == key.rstrip("/")), "")
        if program.channel == "push":
            key = ""  # a push notification opens the product
        elif not key and program.channel in BUTTON_CHANNELS:
            where = f"points to {_named(program.link)}, which is none of your pages" if program.link else ""
            notes.append(
                f"{label} {where or 'does not say where its button leads'}. Its message has no button yet."
            )
        usable.append(program.model_copy(update={"link": key}))
    return sorted(usable, key=lambda p: p.priority), notes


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
        "# (knowledge/internal/retention.md). Each message of an active program becomes a template that the\n"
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
    settled: SettledPlan,
    programs: list[RetentionProgram],
) -> list[ChecklistItem]:
    """What the team needs from people: what everything depends on first, what is there already last."""
    channels = settled.channels
    assert state.model is not None
    items = [
        ChecklistItem(
            "A language model",
            "Your team plans, writes and checks with it. Without one it only makes placeholders.",
            "high",
            "access",
            done=state.model.provider != "offline",
        )
    ]
    names = {a.key: a.name for a in profile.audiences}
    by_hand = channels.by_hand()
    accounts = [
        channels.called(n)
        for n, conf in channels.configured.items()
        if conf["kind"] == "social" and n not in by_hand
    ]
    if accounts:
        items.append(
            ChecklistItem(
                f"Access to your {'account' if len(accounts) == 1 else 'accounts'} on {join(accounts)}",
                "Until then the posts are written to files, not published (docs/adapters.md).",
                "high",
                "access",
            )
        )
    if by_hand:
        items.append(
            ChecklistItem(
                f"Someone who posts on {join([channels.called(n) for n in by_hand])}",
                "Your team writes these posts, but cannot put them up itself. One of you does.",
                "medium",
                "people",
            )
        )
    home = next(iter(_known_links(profile).values()), "")
    for name, conf in channels.configured.items():
        called = channels.called(name)
        if conf["kind"] == "social":
            if conf["settings"]["network"] in NETWORKS_WITHOUT_LINKS and home:
                link = add_utm(
                    home, source=name, medium=UTMConfig().medium_social, campaign=settled.season["campaign"]
                )
                items.append(
                    ChecklistItem(
                        f"The link in your {called} profile: {link}",
                        "Nobody can tap a link in a post there, so posts send people to the one in your "
                        "profile. With this one you also see how many came from there.",
                        "high",
                        "data",
                    )
                )
            if conf["settings"]["network"] == "instagram":
                items.append(
                    ChecklistItem(
                        "Pictures for Instagram",
                        "Instagram takes no post without one. Give a post its picture on the dashboard; your "
                        "team can use it again. You can also list pictures in knowledge/assets.yaml.",
                        "high",
                        "content",
                    )
                )
            continue
        items.append(
            ChecklistItem(
                f"An email service for {_named(called)}",
                "Until then its emails are written to files (docs/adapters.md).",
                "high",
                "access",
            )
        )
        for key in conf["audiences"]:
            who = names.get(key, "everyone")
            items.append(
                ChecklistItem(
                    f"The addresses of {who} who agreed to get {_named(called)}",
                    "Emails go only to people who asked for them, so every address needs a record of that "
                    "(docs/compliance.md).",
                    "high",
                    "legal",
                )
            )
    org = profile.organization
    missing = [
        label
        for key, label, needed in (
            ("imprint_url", "legal notice (imprint) page", needs_imprint(profile)),
            ("privacy_url", "privacy page", True),
            ("contact_email", "contact email", True),
            ("address", "postal address", True),
        )
        if needed and not getattr(org, key)
    ]
    items.append(
        ChecklistItem(
            "Legal details for the foot of every email" + (f": {', '.join(missing)}" if missing else ""),
            "No email goes out without them. They are in knowledge/facts.yaml.",
            "high",
            "legal",
            done=not missing,
            page="look",
        )
    )
    items.append(
        ChecklistItem(
            "Who says OK, and on which days",
            (f"You said: {full(_oneline(profile.approvals))} " if profile.approvals else "")
            + "Nothing goes out without a person's OK. approvals.rota in config.yaml sends each day's "
            "messages to the right one.",
            "high",
            "people",
        )
    )
    counted = sentence(metric_name(_result_metric(profile)))
    items.append(
        ChecklistItem(
            f"{counted} per day, with the tags of the links they came from",
            "Only that shows which post or email brings people. A database view, an address or a CSV file "
            "will do (docs/measurement.md).",
            "high",
            "data",
        )
    )
    if programs:
        items.append(
            ChecklistItem(
                "A way for your product to take approved messages",
                "An address it can be called at, or a folder it reads (docs/retention.md). Until then they "
                "are written to files and reach nobody.",
                "high",
                "access",
            )
        )
    items += [_program_need(program, profile) for program in programs]
    items.append(
        ChecklistItem(
            "Your logo, colours and fonts",
            "Emails and images follow them.",
            "medium",
            "content",
            done=bool(state.brand.provided),
            page="look",
        )
    )
    if channels.elsewhere:
        kinds = ", ".join(sorted({c.kind for c in channels.elsewhere}))
        items.append(
            ChecklistItem(
                f"People to write to: {kinds}",
                "Your team drafts these messages; one of you sends them.",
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


def needs_imprint(profile: ProductProfile) -> bool:
    return any(imprint_needed(profile.timezone, language) for language in profile.languages or ["en"])


def _program_need(program: RetentionProgram, profile: ProductProfile) -> ChecklistItem:
    """What the product has to do for a program: know when, fill in, leave some out, report."""
    parts = []
    if program.events:
        unrecorded = _unrecorded(program, profile)
        missing = f" (it does not record {', '.join(unrecorded)} yet)" if unrecorded else ""
        parts.append(f"It needs to know: {', '.join(program.events)}{missing}.")
    if program.variables:
        parts.append(f"It fills in {', '.join(v.name for v in program.variables)} for each person.")
    metric = _oneline(program.metric).rstrip(".") or "what became of them"
    if program.holdout_percent:
        parts.append(
            f"It leaves out {program.holdout_percent}% of the people to compare against, and reports for "
            f"both groups: {metric}."
        )
    else:
        parts.append(f"It reports: {metric}. Without people left out to compare against, that proves little.")
    if program.consent:
        parts.append(f"It may send this because of: {_oneline(program.consent).rstrip('.')}.")
    if not program.link and program.channel in BUTTON_CHANNELS:
        parts.append(
            "The message has no button yet: give the page it leads to under Keeping people, or later in "
            "knowledge/facts.yaml and as cta_link in retention.yaml."
        )
    kind = PRODUCT_MESSAGES[program.channel].lower() if program.channel != "sms" else "SMS from your product"
    return ChecklistItem(
        f"Your product sends {_named(program.name)} ({kind})",
        " ".join([*parts, "See docs/retention.md."]),
        "high" if program.priority == 1 else "medium",
        "access",
        page="keep" if not program.link and program.channel in BUTTON_CHANNELS else "",
    )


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
        "1. Read knowledge/facts.yaml and knowledge/claims.md line by line: your team takes them as the "
        "truth and says them in public. What only the team may know is in knowledge/internal.",
        "2. `marketing-agent -c config.yaml doctor` checks the setup.",
        "3. `marketing-agent -c config.yaml serve` starts the team and its dashboard.",
        "",
    ]
    return "\n".join(parts)


# --------------------------------------------------------------------------- rendering and writing


def render_project(
    state: OnboardingState, store: OnboardingStore, *, today: dt.date, base_url: str = DEFAULT_BASE_URL
) -> ProjectDraft:
    if state.model is None or state.profile is None or state.plan is None or state.retention is None:
        raise OnboardingError("the interview, the plan and the retention strategy are not finished yet")
    profile, plan = state.known(), state.plan
    settled = settle_plan(plan, profile)
    channels, season = settled.channels, settled.season
    programs, left_out = settle_programs(state.retention, profile)
    notes = [*settled.notes, *left_out]
    product_channel = (
        unique("product", set(channels.configured) | set(RESERVED_CHANNELS), sep="-") if programs else None
    )
    season_text = (
        f"# Drafted during onboarding on {today.isoformat()}. Phases, moments and their reasons are\n"
        "# explained in knowledge/internal/strategy.md. Adjust dates and budgets freely; see\n"
        "# docs/configuration.md.\n\n"
        + yaml.safe_dump(season, sort_keys=False, allow_unicode=True, width=110)
    )
    claims = "\n".join(f"- {_oneline(c)}" for c in profile.claims) or NO_CLAIMS
    faq = "\n\n".join(f"## {_oneline(e.question)}\n\n{e.answer.strip()}" for e in profile.faq) or "(none yet)"
    voice = profile.voice.strip() or "(Describe how the product speaks to each audience.)"
    files = {
        "config.yaml": _config(state, profile, channels, product_channel, base_url),
        "season.yaml": season_text,
        "retention.yaml": _retention_file(programs, profile, product_channel, today),
        "knowledge/facts.yaml": _facts(profile, today),
        "knowledge/voice.md": f"# Voice\n\n{voice}\n",
        "knowledge/claims.md": "# Approved claims\n\nStatements agents may repeat. Delete any you would not "
        f"sign.\n\n{claims}\n",
        "knowledge/faq.md": f"# Questions people ask\n\n{faq}\n",
        "knowledge/docs/product.md": _product_doc(profile),
        "knowledge/docs/audiences.md": _audiences_doc(profile),
        "knowledge/internal/business.md": _business_doc(profile),
        "knowledge/internal/strategy.md": _strategy_doc(plan, season, channels, today),
        "knowledge/internal/retention.md": _retention_doc(state.retention, programs, profile, today),
    }
    copies: dict[str, Path] = {}
    if state.brand.provided:
        files["knowledge/docs/brand.md"] = _brand_doc(state)
        for name in state.brand.files:
            source = store.brand / name
            if source.is_file():
                copies[f"knowledge/brand/{name}"] = source
            else:
                notes.append(f"{_named(name)} from your brand kit is no longer in {store.brand}.")
    items = checklist(state, profile, plan, settled, programs)
    files["NEXT-STEPS.md"] = _next_steps(items, today)
    return ProjectDraft(
        files=dict(sorted(files.items())),
        copies=dict(sorted(copies.items())),
        checklist=items,
        notes=notes,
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
    state: OnboardingState,
    store: OnboardingStore,
    *,
    today: dt.date,
    overwrite: bool = False,
    base_url: str = DEFAULT_BASE_URL,
) -> list[str]:
    """Validate the draft, then write it into the project folder. Returns the paths written."""
    draft = render_project(state, store, today=today, base_url=base_url)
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
