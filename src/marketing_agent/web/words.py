"""The dashboard's words: what a person reads in place of the system's own names.

Everything the pages say about a kind of message, a status, a channel, a job or a log entry comes from here,
so one thing has one name everywhere, and none of it needs an explanation.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from marketing_agent.channels.base import NETWORKS, channel_network
from marketing_agent.clock import to_local
from marketing_agent.config import AppConfig
from marketing_agent.models import ActionKind
from marketing_agent.retention import TemplateSpec

PRODUCT_MESSAGES = {
    "email": "Email from your product",
    "in_app": "Message inside your product",
    "push": "Push notification from your product",
    "sms": "SMS from your product",
}
# The planner budgets by kind; people read "4 posts, 1 email" there.
KIND_COUNTS = {
    ActionKind.SOCIAL_POST.value: ("post", "posts"),
    ActionKind.EMAIL_CAMPAIGN.value: ("email", "emails"),
    ActionKind.OUTREACH.value: ("personal email", "personal emails"),
}


def count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def sentence(text: str) -> str:
    """``text`` as the start of a line: the first letter large, the rest as it is. An address stays one."""
    return text if text.startswith(("https://", "http://")) else text[:1].upper() + text[1:]


def full(text: str) -> str:
    """``text`` as a whole sentence: the first letter large, and a full stop unless it has its own end."""
    text = sentence(text.strip())
    return text if not text or text.rstrip("\"'\u201d\u2019)")[-1:] in ".!?…:" else f"{text}."


def join(parts: list[str]) -> str:
    """'a', 'a and b', 'a, b and c'."""
    if len(parts) < 2:
        return "".join(parts)
    return f"{', '.join(parts[:-1])} and {parts[-1]}"


_PLACEHOLDER = re.compile(r"\{+\s*([a-z][a-z0-9_]*)\s*\}+")
_INTERNAL_NAME = re.compile(r"(?<![\w/.@=&?-])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![\w/@=]|\.\w)")


def plain(text: str, spec: TemplateSpec | None = None) -> str:
    """What a model wrote, without the system's own names: 'site_added' reads 'site added' (addresses keep
    their underscores), and a placeholder such as {first_name} reads like its example value."""
    examples = {v.name: v.example for v in spec.variables} if spec else {}
    text = _PLACEHOLDER.sub(lambda m: examples.get(m[1], m[0]), text)
    return _INTERNAL_NAME.sub(lambda m: m[0].replace("_", " "), text)


_LINK = re.compile(r"https?://\S+")
_LOOSE_END = " :;,-\u2013\u2014"


def short(text: str, limit: int = 80) -> str:
    """One line to know a message by: without its links, and cut at a word."""
    line = " ".join(_LINK.sub("", text).split()).rstrip(_LOOSE_END)
    if len(line) <= limit:
        return line
    return line[:limit].rsplit(" ", 1)[0].rstrip(_LOOSE_END + ".") + "…"


# --------------------------------------------------------------------------- places and kinds


def places(networks: Mapping[str, str]) -> Callable[[str], str]:
    """How people know each of these channels, given its network: LinkedIn, not ``linkedin_de``. Two channels
    of the same network keep their own names, so they can be told apart."""

    def name(channel: str) -> str:
        own = channel.replace("_", " ").replace("-", " ").strip()
        network = networks.get(channel, "")
        label = NETWORKS.get(network)
        if label is None:
            return sentence(own)
        return label if list(networks.values()).count(network) < 2 else f"{label} ({own})"

    return name


def place(cfg: AppConfig, channel: str) -> str:
    """A channel of the project as people know it."""
    conf = cfg.channels.get(channel)  # personal emails and switched-off channels have none
    if conf and conf.kind == "product":
        return "Your product"
    networks = {name: channel_network(cfg, name) or "" for name in cfg.enabled_channels("social")}
    if conf:
        networks[channel] = channel_network(cfg, channel) or ""
    return places(networks)(channel)


def what(cfg: AppConfig, kind: str, channel: str, spec: TemplateSpec | None = None) -> str:
    if spec is not None:
        return PRODUCT_MESSAGES.get(spec.channel, "Message from your product")
    if kind == ActionKind.SOCIAL_POST.value:
        return f"{place(cfg, channel)} post"
    if kind == ActionKind.EMAIL_CAMPAIGN.value:
        same = cfg.enabled_channels("email")
        return "Email" if len(same) < 2 else f"Email ({place(cfg, channel)})"
    if kind == ActionKind.OUTREACH.value:
        return "Personal email"
    return kind.replace("_", " ").capitalize()


def this(what: str) -> str:
    """A kind of message inside a sentence: 'this LinkedIn post', 'this email from your product'."""
    first = what.split(" ", 1)[0]
    named = first in NETWORKS.values() or first.isupper()  # X, SMS
    return f"this {what if named else what[:1].lower() + what[1:]}"


# --------------------------------------------------------------------------- time


def day(value: date, today: date) -> str:
    """'today', 'tomorrow', 'Thu 24 Dec', with the year only when it is far away."""
    near = {0: "today", 1: "tomorrow", -1: "yesterday"}.get((value - today).days)
    if near:
        return near
    text = f"{value:%a} {value.day} {value:%b}"
    return text if abs((value - today).days) < 300 else f"{text} {value.year}"


def moment(value: datetime, tz: ZoneInfo, now: datetime) -> str:
    local = to_local(value, tz)
    return f"{day(local.date(), to_local(now, tz).date())}, {local:%H:%M}"


def span(delta: timedelta) -> str:
    """How long ago something started: '40 seconds', '3 minutes', '2 hours'."""
    seconds = max(0, int(delta.total_seconds()))
    if seconds < 90:
        return count(seconds, "second")
    if seconds < 90 * 60:
        return count(round(seconds / 60), "minute")
    if seconds < 36 * 3600:
        return count(round(seconds / 3600), "hour")
    return count(round(seconds / 86400), "day")


_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_SHORT = {name[:3].lower(): name for name in _WEEKDAYS}


def _weekday(token: str) -> str | None:
    """APScheduler counts from Monday = 0 and also takes mon, tue, ..."""
    if token.isdigit():
        return _WEEKDAYS[int(token)] if int(token) < 7 else None
    return _SHORT.get(token.lower()[:3])


def schedule(expr: str | None) -> str:
    """A cron expression in words; one that is too special to put into words is shown as it is."""
    if not expr:
        return "only when you ask"
    parts = expr.split()
    fallback = f"on the schedule {expr}"
    if len(parts) != 5:
        return fallback
    minute, hour, dom, month, dow = parts
    every = re.fullmatch(r"\*/(\d+)", minute)
    if (hour, dom, month, dow) == ("*", "*", "*", "*"):
        if every:
            return f"every {count(int(every[1]), 'minute')}" if every[1] != "1" else "every minute"
        return "every minute" if minute == "*" else "every hour" if minute.isdigit() else fallback
    if not (minute.isdigit() and hour.isdigit() and month == "*"):
        return fallback
    at = f"at {int(hour):02d}:{int(minute):02d}"
    if dom == "*" and dow == "*":
        return f"every day {at}"
    if dom == "*":
        if match := re.fullmatch(r"(\w+)-(\w+)", dow):
            first, last = _weekday(match[1]), _weekday(match[2])
            return f"{first} to {last} {at}" if first and last else fallback
        days = [_weekday(token) for token in dow.split(",")]
        if all(days):
            return f"{join([f'{d}s' for d in days if d])} {at}"
    elif dom.isdigit() and dow == "*":
        return f"on day {dom} of every month {at}"
    return fallback


# --------------------------------------------------------------------------- the team


# Each member of the team: the jobs that are theirs, and what they do.
TEAM: list[tuple[str, tuple[str, ...], str]] = [
    ("Planner", ("plan",), "decides what to say next, where and when, from your year plan and the results"),
    (
        "Writer and Checker",
        ("prepare",),
        "write each message and compare it with your facts, links and dates before you see it",
    ),
    ("Publisher", ("publish",), "sends what you said OK to, at its time, and nothing else"),
    ("Analyst", ("signals", "analyst"), "collects the numbers and writes a report about what worked"),
    ("Scout", ("scout",), "looks for places and people worth approaching"),
]
JOB_NOW = {
    "plan": "is deciding what to say next",
    "prepare": "are writing and checking",
    "publish": "is sending",
    "signals": "is collecting numbers",
    "analyst": "is writing the report",
    "scout": "is looking for places to reach",
}
JOB_BUTTON = {
    "plan": "Plan now",
    "prepare": "Write now",
    "publish": "Send what is due",
    "signals": "Collect numbers now",
    "analyst": "Write a report now",
    "scout": "Look now",
}


def member(job: str) -> str:
    return next((name for name, jobs, _ in TEAM if job in jobs), job)


def often(days: int) -> str:
    """How often something comes that has ``days`` between two times."""
    if days == 1:
        return "a day"
    if days == 7:
        return "a week"
    if 28 <= days <= 31:
        return "a month"
    return f"every {count(days // 7, 'week') if days % 7 == 0 else count(days, 'day')}"


def rhythm(days: int) -> str:
    """How often people on a mailing list get an email, when ``days`` lie between two of them at least."""
    return f"at most one email {often(days)}"


def per_week(budget: Mapping[str, int], emails: float | None = None) -> str:
    """What a phase brings: "3 posts and 1 email a week". ``emails`` is how many a week the mailing lists take
    at most; where that is less than one: "3 posts a week, an email every 2 weeks"."""
    left, seldom, email = {k: n for k, n in budget.items() if n}, "", ActionKind.EMAIL_CAMPAIGN.value
    if emails is not None and left.get(email, 0) > emails:
        left[email] = int(emails)
        if not left[email]:
            del left[email]
            seldom = f"an email {often(round(7 / emails))}" if emails else ""
    parts = [count(n, *KIND_COUNTS.get(kind, (kind.replace("_", " "),))) for kind, n in left.items()]
    return ", ".join(part for part in (f"{join(parts)} a week" if parts else "", seldom) if part)


def outcome(job: str, status: str, summary: Mapping[str, Any], error: str | None) -> str:
    """What a finished run did, in one line."""
    if status == "running":
        return "at work"
    if status == "error":
        return f"did not finish: {error or 'no reason recorded'}"

    def n(key: str) -> int:
        value = summary.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    parts: list[str] = []
    if job == "plan":
        parts = [f"planned {count(n('created'), 'message')}"] if n("created") else []
        parts += [f"dropped {n('skipped')} the rules do not allow"] if n("skipped") else []
        parts += [f"called off {n('cancelled')}"] if n("cancelled") else []
        parts += [f"let {n('let_go')} go whose day had passed"] if n("let_go") else []
        parts = parts or ["had nothing to add"]
    elif job == "prepare":
        parts = [f"wrote {count(n('submitted'), 'message')}"] if n("submitted") else []
        parts += [f"{count(n('needs_attention'), 'needs', 'need')} your help"] if n("needs_attention") else []
        parts += [f"{n('errors')} could not be written"] if n("errors") else []
        parts = parts or ["had nothing to write"]
    elif job == "publish":
        if summary.get("paused"):
            return "sent nothing: publishing is paused"
        parts = [f"sent {count(n('published'), 'message')}"] if n("published") else []
        parts += [f"{n('failed')} did not go out"] if n("failed") else []
        parts += [f"will try {n('retrying')} again"] if n("retrying") else []
        parts += [f"moved {n('deferred')} to a better time"] if n("deferred") else []
        parts += [f"gave {n('missed')} back whose day had passed"] if n("missed") else []
        parts += [f"{count(n('flagged'), 'needs', 'need')} a look"] if n("flagged") else []
        parts = parts or ["had nothing to send"]
    elif job == "signals":
        total = sum(v for v in summary.values() if isinstance(v, int) and not isinstance(v, bool))
        parts = [f"collected {count(total, 'number')}"] if total else ["found no new numbers"]
    elif job == "analyst":
        parts = ["wrote a report"]
    elif job == "scout":
        parts = [f"found {count(n('added'), 'new place')}" if n("added") else "found nothing new"]
    return ", ".join(parts)


# --------------------------------------------------------------------------- the log


_AGENTS = {
    "agent:planner": "Planner",
    "agent:writer": "Writer",
    "agent:checker": "Checker",
    "agent:publisher": "Publisher",
    "agent:analyst": "Analyst",
    "agent:signals": "Analyst",
    "agent:scout": "Scout",
    "agent": "Checker",
    "policy:auto": "Your rules",
    "policy:auto_with_veto": "Your rules",
    "recipient": "A recipient",
    "cli": "You, on the command line",
    "local@localhost": "You",
}
_EVENTS = {
    "item.planned": "planned it",
    "plan.skipped": "dropped an idea the rules do not allow",
    "item.drafted": "wrote it",
    "write.failed": "could not write it",
    "item.submitted": "found no problem that stops it",
    "item.check_failed": "could not let it pass",
    "item.rechecked": "had it checked again",
    "knowledge.added": "added to your facts",
    "picture.added": "added a picture",
    "item.picture_chosen": "gave it a picture",
    "item.approved": "gave the OK",
    "item.handed_off": "took it, to send it personally",
    "item.handed_back": "gave it back without sending it",
    "item.rejected": "said no",
    "item.vetoed": "stopped it",
    "item.approval_withdrawn": "took the OK back",
    "item.restored": "brought it back",
    "item.cancelled": "called it off",
    "item.let_go": "let it go, because its day had passed",
    "item.missed": "gave it back: its day passed before it could go out",
    "item.rescheduled": "moved it",
    "item.edited": "changed the text",
    "item.change_asked": "asked for a change",
    "item.test_sent": "sent a test",
    "item.published": "sent it",
    "item.stuck": "found it interrupted while sending and asked for a look",
    "publish.blocked": "held it back",
    "publish.conflict": "held it back: it changed while it was being sent",
    "publish.deferred": "moved it to a better time",
    "publish.failed": "could not send it",
    "publish.retry": "could not send it yet and will try again",
    "report.created": "wrote a report",
    "scout.batch": "looked for places to reach",
    "signals.imported": "collected numbers",
    "contacts.imported": "added contacts",
    "contact.unsubscribed": "unsubscribed",
    "candidate.updated": "sorted a place to reach",
    "job.started_manually": "asked the team to work now",
    "system.paused": "paused everything",
    "system.resumed": "started sending again",
    "user.login": "signed in",
}


def actor(cfg: AppConfig, name: str | None) -> str:
    if not name:
        return "The team"
    if name in _AGENTS:
        return _AGENTS[name]
    user = cfg.auth.user(name)
    return user.name if user and user.name else name


def event(action: str) -> str:
    return _EVENTS.get(action, action.replace(".", " ").replace("_", " "))
