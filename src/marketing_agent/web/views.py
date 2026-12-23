"""What each page of the dashboard shows, gathered from the stored items, the plan and the results.

Every page answers one question: *Today* what goes out and whether it needs you, *Plan* what the team works
towards, *Results* what it brought, *Team* who does what and when. The names a person reads come from
:mod:`marketing_agent.web.words`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from marketing_agent.app import App
from marketing_agent.channels.base import channel_max_length, channel_needs_media
from marketing_agent.clock import local_to_utc, to_local
from marketing_agent.db import AuditRow, CandidateRow, ItemRow, JobRunRow, ReportRow
from marketing_agent.knowledge import Asset
from marketing_agent.languages import language_name
from marketing_agent.measurement import STATS_SOURCE, Results, metric_name, results
from marketing_agent.models import (
    SENT_STATUSES,
    TIMELESS_KINDS,
    TROUBLE_STATUSES,
    ActionKind,
    Autonomy,
    Content,
    ItemStatus,
)
from marketing_agent.pictures import library_for
from marketing_agent.policy import ON_TIME
from marketing_agent.rendering import RenderedEmail, markdown_to_text, render_email
from marketing_agent.repository import content_of, list_items, report_of, status_counts
from marketing_agent.retention import TemplateSpec, fill_content, spec_of
from marketing_agent.signals import summarize
from marketing_agent.utm import untag_links
from marketing_agent.web import words
from marketing_agent.web.skyline import Year, skyline

ROAD_DAYS = 14
JOB_LEASE = timedelta(minutes=30)  # a run without an end after this long was interrupted
WRITING = (ItemStatus.PLANNED, ItemStatus.CHECK_FAILED)
GOING = (ItemStatus.SCHEDULED, ItemStatus.PUBLISHING)
# Rules whose objection ends when someone puts what the message says among the facts.
DOUBTS = frozenset({"unknown_date", "unknown_link", "internal_number"})
# What the model review reports that no fact can settle.
NO_DOUBTS = frozenset(
    {"wrong_language", "placeholder", "unsuitable", "personal_data", "template", "timing", "style"}
)
NEXT_STEPS_FILE = "NEXT-STEPS.md"


@dataclass
class Card:
    """One message in a list. ``tone`` is how far it has come: writing, waiting (for an OK), trouble, going,
    out or off. ``state`` says the same in words, and with ``verb`` in front it completes a sentence."""

    id: str
    what: str
    title: str
    at: datetime
    when: str
    time: str
    tone: str
    state: str
    verb: str = ""
    language: str = ""
    trial: bool = False
    url: str | None = None


@dataclass
class Picture:
    """A message as its reader sees it. ``view`` says how to draw it: email, post, app, phone, letter, or none
    before it is written. A template's variables hold their example values."""

    view: str
    sender: str = ""
    content: Content | None = None
    email: RenderedEmail | None = None
    text: str = ""
    limit: int | None = None
    place: str = ""
    picture_first: bool = False  # a post that is a picture with words below it


@dataclass
class Review:
    """One message with everything a person needs to decide on it."""

    card: Card
    item: ItemRow
    content: Content | None  # as stored: a template keeps its {{ variables }}
    spec: TemplateSpec | None
    pic: Picture
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    checked: bool = False
    doubted: bool = False  # the checker questions whether something is true, which a person can confirm
    overrule: bool = False  # the model objects to something, and a person may still say OK
    pictures: list[Asset] | None = None  # when it cannot go out without a picture: those it could have
    at_work: bool = False  # the writer has it in hand right now
    to: str = ""
    timing: str = ""
    why: str = ""
    ok: str = ""  # the label of the OK button; empty when there is nothing to say OK to
    late: bool = False
    suggested: str = ""
    planned: str = ""
    trial_note: str = ""
    mailto: str = ""


@dataclass
class Day:
    date: date
    name: str
    month: str
    today: bool
    cards: list[Card] = field(default_factory=list)


@dataclass
class Duty:
    job: str
    button: str
    schedule: str
    next: str
    last: str
    last_when: str
    running: bool
    failed: bool


@dataclass
class Member:
    name: str
    does: str
    duties: list[Duty]


@dataclass
class Bar:
    name: str
    value: float
    width: float
    ours: bool  # it came through a channel the team writes for


class Views:
    def __init__(self, app: App, *, on_timer: bool = True) -> None:
        self.app = app
        self.cfg = app.cfg
        self.on_timer = on_timer  # whether this process runs the jobs on their schedule
        self.writing: set[str] = set()  # messages the writer was asked for one by one, outside its job

    # ------------------------------------------------------------------ helpers

    @property
    def now(self) -> datetime:
        return self.app.clock.now()

    @property
    def today(self) -> date:
        return to_local(self.now, self.app.tz).date()

    def moment(self, value: datetime | None) -> str:
        return words.moment(value, self.app.tz, self.now) if value else ""

    def product(self) -> str:
        return self.cfg.brand.name or self.app.kb.facts.product.name

    def is_trial(self, channel: str) -> bool:
        """Whether a channel only writes to the outbox folder instead of reaching anyone."""
        conf = self.cfg.channels.get(channel)
        return conf is not None and conf.type == "console" and not self.by_hand(channel)

    def by_hand(self, channel: str) -> bool:
        """Whether a person puts up what the team writes for this channel."""
        return self.cfg.policy.channel_autonomy.get(channel) == Autonomy.DRAFT_ONLY.value

    @staticmethod
    def _spec(item: ItemRow) -> TemplateSpec | None:
        return spec_of(item.brief) if item.kind == ActionKind.RETENTION_MESSAGE.value else None

    def _state(self, item: ItemRow, spec: TemplateSpec | None) -> tuple[str, str, str]:
        """Tone, verb and state of a card."""
        status = ItemStatus(item.status)
        when = self.moment(item.scheduled_for)
        if status == ItemStatus.PLANNED:
            return "writing", "is", "still to be written"
        if status == ItemStatus.CHECK_FAILED:
            return "writing", "is", "being written again"
        if status == ItemStatus.PENDING_APPROVAL:
            return "waiting", "", "needs an OK"
        if status in TROUBLE_STATUSES:
            if status == ItemStatus.FAILED:
                return "trouble", "", "did not go out"
            return "trouble", "", "needs a picture" if _lacks_a_picture(item) else "needs help"
        if status == ItemStatus.PUBLISHING:
            return "going", "is", "going out right now"
        if status == ItemStatus.SCHEDULED:
            if spec:
                return "going", "", "goes to your product with the next send"
            on_its_own = item.approved_by == "policy:auto_with_veto"
            return "going", "", f"goes out {when}" + (" unless you stop it" if on_its_own else "")
        if status == ItemStatus.PUBLISHED:
            sent = self.moment(item.published_at or item.scheduled_for)
            if spec:
                return "out", "has been", f"with your product since {sent}"
            return "out", "was", f"sent {sent}"
        if status == ItemStatus.HANDED_OFF:
            do = "post" if item.kind == ActionKind.SOCIAL_POST.value else "send"
            who = words.actor(self.cfg, item.approved_by)
            return "out", "is", f"yours to {do}" if who == "You" else f"with {who} to {do}"
        if status == ItemStatus.REJECTED:
            return "off", "", "will not go out"
        if spec:
            return "off", "was", "called off"
        return "off", "was", f"let go: {item.error}"

    def says(self, item: ItemRow, card: Card, *, may_decide: bool) -> str:
        """How a message stands, as the headline of its page."""
        state = card.state
        if may_decide:  # the lists say it for everyone, the page for the person who reads it
            state = {"needs an OK": "needs your OK", "needs help": "needs your help"}.get(state, state)
        it = words.this(card.what)
        return " ".join(part for part in (words.sentence(it), card.verb, state) if part)

    # ------------------------------------------------------------------ messages

    def card(self, item: ItemRow) -> Card:
        spec = self._spec(item)
        content = content_of(item)
        if content and spec:
            content = fill_content(content, spec)
        title = ""
        if content:
            lines = (words.short(markdown_to_text(line)) for line in content.body.splitlines())
            title = words.short(content.subject or content.headline or "") or next(filter(None, lines), "")
        tone, verb, state = self._state(item, spec)
        several = len(self.cfg.project.languages) > 1
        return Card(
            id=item.id,
            what=words.what(self.cfg, item.kind, item.channel, spec),
            title=title or words.short((item.brief or {}).get("intent", "")),
            at=item.scheduled_for,
            when=words.plain(spec.when, spec) if spec else self.moment(item.scheduled_for),
            time=f"{to_local(item.scheduled_for, self.app.tz):%H:%M}",
            tone=tone,
            state=state,
            verb=verb,
            language=language_name(item.language) if several else "",
            trial=self.is_trial(item.channel),
            url=item.external_url if (item.external_url or "").startswith("http") else None,
        )

    def picture(self, item: ItemRow, content: Content | None) -> Picture:
        """``content`` as the reader of ``item`` would see it; it need not be saved."""
        out = Picture(view="none", sender=self.product(), place=words.place(self.cfg, item.channel))
        if content is None:
            return out
        spec = self._spec(item)
        if spec:
            content = fill_content(content, spec)
            out.view = {"email": "email", "in_app": "app"}.get(spec.channel, "phone")
            out.limit = spec.max_body
        elif item.kind == ActionKind.EMAIL_CAMPAIGN.value:
            out.view = "email"
        elif item.kind == ActionKind.OUTREACH.value:
            out.view = "letter"
        else:
            out.view = "post"
            if item.channel in self.cfg.channels:
                out.limit = channel_max_length(self.cfg, item.channel)
                out.picture_first = channel_needs_media(self.cfg, item.channel)
        out.content = content
        out.text = content.social_text() if out.view == "post" else content.body
        if out.view == "letter":  # for a mail program that takes plain text only
            out.text = markdown_to_text(untag_links(content.body))
        if out.view == "email":
            conf = self.cfg.channels.get(item.channel)
            audience = conf.audiences.get(item.audience or "") if conf else None
            out.email = self._email(item, content, audience.description if audience else "")
        return out

    def _email(self, item: ItemRow, content: Content, note: str) -> RenderedEmail:
        return render_email(
            content,
            self.app.kb,
            language=item.language,
            unsubscribe=f"{self.cfg.project.public_base_url}/unsubscribe/preview",
            audience_note=note,
            brand=self.cfg.brand,
        )

    def review(self, session: Session, item: ItemRow) -> Review:
        content, report, spec = content_of(item), report_of(item), self._spec(item)
        card = self.card(item)
        out = Review(card=card, item=item, content=content, spec=spec, pic=self.picture(item, content))
        brief = item.brief or {}
        status = ItemStatus(item.status)
        if report and card.tone != "writing":  # else it speaks of the version that is being replaced
            out.checked = True
            out.problems = [i.message for i in report.blocking]
            out.notes = [i.message for i in report.doubts + report.warnings]
            if status == ItemStatus.NEEDS_ATTENTION and report.lacks_a_picture:
                out.pictures = library_for(self.app, item.kind, item.channel)
            out.doubted = any(
                i.code in DOUBTS or (i.source == "llm" and i.code not in NO_DOUBTS) for i in report.errors
            )
        if card.tone == "trouble" and item.error and (status == ItemStatus.FAILED or not out.problems):
            out.problems.append(item.error)
        out.at_work = card.tone == "writing" and (
            item.id in self.writing or self.is_running(session, "prepare")
        )

        out.to = self._recipients(item, spec, content)
        why = spec.hypothesis if spec else brief.get("reason") or brief.get("angle") or ""
        out.why = words.plain(why, spec)
        out.planned = f"{to_local(item.scheduled_for, self.app.tz):%Y-%m-%dT%H:%M}"
        if spec:
            out.timing = f"Your product sends it: {words.plain(spec.when or spec.trigger, spec)}"
        elif card.tone in ("waiting", "writing", "trouble") or status == ItemStatus.HANDED_OFF:
            out.timing = f"Planned for {card.when}"

        if status == ItemStatus.PENDING_APPROVAL and not out.problems:
            out.overrule = bool(report and report.doubts)
            personal = item.autonomy == Autonomy.DRAFT_ONLY.value
            # A minute early, so that the page asks for a new time before the OK is refused.
            missed = item.scheduled_for < self.now - ON_TIME + timedelta(minutes=1)
            out.late = missed and not spec and not personal
            out.ok = (
                f"OK, I'll {'post' if out.pic.view == 'post' else 'send'} it myself"
                if personal
                else "OK, give it to the product"
                if spec
                else "OK, send it"
            )
        if out.late or status in TROUBLE_STATUSES:
            out.suggested = self._next_slot(session, item)
        if card.trial and card.tone in ("waiting", "going", "writing"):
            what_happens = "handed over" if spec else "sent"
            out.trial_note = (
                f"Trial run: {words.place(self.cfg, item.channel)} is not connected yet. After an OK the "
                f"message is saved to a file on this computer, not {what_happens}."
            )
        if out.pic.view == "letter" and content:
            out.mailto = _mailto(content, out.pic.text)
        return out

    def _recipients(self, item: ItemRow, spec: TemplateSpec | None, content: Content | None) -> str:
        if spec:
            return spec.audience_name or spec.audience
        if item.kind == ActionKind.OUTREACH.value:
            return (content.recipient if content else "") or (item.brief or {}).get("notes") or ""
        conf = self.cfg.channels.get(item.channel)
        if conf and item.audience in conf.audiences:
            return conf.audiences[item.audience].description or words.plain(item.audience)
        return ""  # a post is for everyone who sees it there

    def _next_slot(self, session: Session, item: ItemRow) -> str:
        """The next time the rules allow at the planned time of day, for the time picker."""
        local_now = to_local(self.now, self.app.tz)
        planned = to_local(item.scheduled_for, self.app.tz)
        when = local_now.replace(hour=planned.hour, minute=planned.minute, second=0, microsecond=0)
        if when < local_now + timedelta(minutes=30):
            when += timedelta(days=1)
        for _ in range(ROAD_DAYS):
            decision = self.app.policy.evaluate(
                session,
                kind=ActionKind(item.kind),
                channel=item.channel,
                audience=item.audience,
                when=when.astimezone(UTC),
                exclude_id=item.id,
                include_pending=False,
            )
            if decision.allowed:
                return f"{to_local(decision.when, self.app.tz):%Y-%m-%dT%H:%M}"
            when += timedelta(days=1)
        return f"{when:%Y-%m-%dT%H:%M}"

    # ------------------------------------------------------------------ today

    def desk(self, session: Session) -> list[ItemRow]:
        """What needs a person: messages that failed to go out, then those that only wait for an OK, then
        those that need more work. Among the ones that wait, what goes out within a day comes first, then
        the templates for the product, which have no time of their own. What missed its time comes last."""
        soon = self.now + timedelta(days=1)

        def turn(item: ItemRow) -> tuple[int, datetime]:
            if item.kind == ActionKind.RETENTION_MESSAGE.value:
                return 1, item.scheduled_for
            missed = item.scheduled_for < self.now - ON_TIME
            return (3 if missed else 0 if item.scheduled_for < soon else 2), item.scheduled_for

        failed = list_items(session, statuses=[ItemStatus.FAILED])
        waiting = sorted(list_items(session, statuses=[ItemStatus.PENDING_APPROVAL]), key=turn)
        return failed + waiting + sorted(list_items(session, statuses=[ItemStatus.NEEDS_ATTENTION]), key=turn)

    def statement(self, session: Session, desk: list[ItemRow], *, may_decide: bool) -> tuple[list[str], str]:
        """Today's headline, line by line, and the sentence under it."""
        waiting = sum(1 for i in desk if i.status == ItemStatus.PENDING_APPROVAL.value)
        trouble = len(desk) - waiting
        lacking = sum(1 for i in desk if i.status == ItemStatus.NEEDS_ATTENTION.value and _lacks_a_picture(i))
        whose = "your" if may_decide else "an"
        if desk:
            parts = []
            if waiting:
                verb = "needs" if waiting == 1 else "need"
                parts.append(f"{words.count(waiting, 'message')} {verb} {whose} OK")
            if trouble:
                verb = "needs" if trouble == 1 else "need"
                number = f"{trouble}" if waiting else words.count(trouble, "message")
                what = "a picture" if lacking == trouble else f"{'your' if may_decide else 'some'} help"
                parts.append(f"{number} {verb} {what}")
            return parts, "Nothing goes out before you say so." if may_decide else ""
        writing = len(list_items(session, statuses=WRITING, limit=500))
        coming = self.next_out(session)
        soon = f"Next out: {coming.when}, {coming.what}. " if coming else ""
        made = (
            f"{words.count(writing, 'message')} {'is' if writing == 1 else 'are'} being written and will "
            "come to you first."
            if writing
            else ""
        )
        if coming or writing or self.standing(session):
            return ["Nothing needs you now"], f"{soon}{made}".strip()
        if self.app.season.phases and not self.app.season.phase_at(self.today):
            title, under = self.headline()
            return [title], under
        return (
            ["Nothing is planned yet"],
            "Your team plans the next two weeks from your year plan, writes each message, checks it against "
            "your facts and brings it here. Nothing goes out before you say OK.",
        )

    def road(self, session: Session) -> list[Day]:
        """The next two weeks, day by day, with every dated message, approved or not yet."""
        items = list_items(
            session,
            statuses=[*GOING, ItemStatus.PENDING_APPROVAL, ItemStatus.NEEDS_ATTENTION, *WRITING],
            limit=500,
        )
        days: dict[date, Day] = {}
        for offset in range(ROAD_DAYS):
            d = self.today + timedelta(days=offset)
            month = f"{d:%B}" if offset == 0 else f"{d:%b}" if d.day == 1 else ""
            days[d] = Day(date=d, name="Today" if offset == 0 else f"{d:%a}", month=month, today=offset == 0)
        for item in items:
            spot = days.get(to_local(item.scheduled_for, self.app.tz).date())
            if spot is not None and item.kind != ActionKind.RETENTION_MESSAGE.value:
                spot.cards.append(self.card(item))
        return list(days.values())

    @staticmethod
    def road_columns(days: Iterable[Day]) -> str:
        """Days with something going out take the room; quiet days keep only their date. The first column also
        holds the page's margin (--edge)."""
        room = [(168, 3) if d.cards else (78 if d.today else 50, 1) for d in days]
        return " ".join(
            f"minmax({f'calc(var(--edge) + {least}px)' if n == 0 else f'{least}px'}, {share}fr)"
            for n, (least, share) in enumerate(room)
        )

    def standing(self, session: Session) -> list[Card]:
        """Messages the product sends on its own whenever someone qualifies: the newest approved version of
        each template whose program is still switched on."""
        rows = list_items(
            session, statuses=[*GOING, *SENT_STATUSES], channel=self.app.retention.hand_off, limit=500
        )
        newest: dict[tuple[str, str], ItemRow] = {}
        for item in sorted(rows, key=lambda r: r.approved_at or r.created_at):
            spec = self._spec(item)
            if spec and self.app.retention.current_spec(
                spec.program, spec.message, email_subject_max=self.cfg.checks.email_subject_max
            ):
                newest[spec.key, item.language] = item
        return [self.card(item) for item in newest.values()]

    def sent(self, session: Session, limit: int = 6) -> list[Card]:
        rows = session.scalars(
            select(ItemRow)
            .where(
                ItemRow.status.in_([s.value for s in SENT_STATUSES]),
                ItemRow.kind != ActionKind.RETENTION_MESSAGE.value,
            )
            .order_by(func.coalesce(ItemRow.published_at, ItemRow.updated_at).desc())
            .limit(limit)
        )
        return [self.card(item) for item in rows]

    def let_go(self, session: Session, limit: int = 6) -> list[Card]:
        """What was called off lately because its day had passed. ``state`` says what it lacked."""
        rows = session.scalars(
            select(ItemRow)
            .where(
                ItemRow.status == ItemStatus.CANCELLED.value,
                ItemRow.kind.not_in([kind.value for kind in TIMELESS_KINDS]),
                ItemRow.scheduled_for >= self.now - timedelta(days=14),
            )
            .order_by(ItemRow.scheduled_for.desc())
            .limit(limit)
        )
        return [replace(self.card(item), state=item.error or "") for item in rows]

    def next_out(self, session: Session) -> Card | None:
        for item in list_items(session, statuses=[ItemStatus.SCHEDULED]):
            if item.kind != ActionKind.RETENTION_MESSAGE.value:
                return self.card(item)
        return None

    def _running(self, session: Session) -> list[JobRunRow]:
        since = datetime.now(UTC) - JOB_LEASE  # runs are recorded in real time, whatever clock the app uses
        return list(
            session.scalars(
                select(JobRunRow).where(JobRunRow.status == "running", JobRunRow.started_at >= since)
            )
        )

    def is_running(self, session: Session, job: str) -> bool:
        return any(run.job == job for run in self._running(session))

    def working(self, session: Session) -> list[str]:
        """The jobs that run right now, in words."""
        return [
            f"{words.member(r.job)} {words.JOB_NOW.get(r.job, 'is at work')}, since "
            f"{to_local(r.started_at, self.app.tz):%H:%M}"
            for r in self._running(session)
        ]

    def stamp(self, session: Session) -> str:
        """Changes whenever something on the pages changed."""
        last_item = session.scalar(select(func.max(ItemRow.updated_at)))
        last_run = session.scalar(select(func.max(JobRunRow.id)))
        return f"{sorted(status_counts(session).items())}|{last_item}|{last_run}|{len(self.working(session))}"

    def log(self, session: Session, rows: Iterable[AuditRow]) -> list[dict[str, Any]]:
        """Log entries in words, with the title of the message each is about."""
        rows = list(rows)
        about = {row.item_id for row in rows if row.item_id}
        titles = {
            item.id: self.card(item).title
            for item in session.scalars(select(ItemRow).where(ItemRow.id.in_(about)))
        }
        return [{**self.entry(row), "title": titles.get(row.item_id or "", "")} for row in rows]

    def entry(self, row: AuditRow) -> dict[str, Any]:
        """One line of the log."""
        details = row.details or {}
        reasons = details.get("reasons")
        said = details.get("reason") or details.get("error") or (reasons and "; ".join(map(str, reasons)))
        job = details.get("job")
        return {
            "when": self.moment(row.ts),
            "who": words.actor(self.cfg, row.actor),
            "did": words.event(row.action),
            "detail": str(said or (words.member(str(job)) if job else "")),
            "item_id": row.item_id,
        }

    # ------------------------------------------------------------------ plan

    def year(self) -> Year | None:
        return skyline(
            self.app.season,
            self.today,
            lambda channel: words.place(self.cfg, channel),
            lists=[name for name, conf in self.cfg.channels.items() if conf.kind == "email"],
            caps=self.cfg.policy.caps,
        )

    def headline(self) -> tuple[str, str]:
        """Where the plan stands today: the page's statement and the sentence under it."""
        phases = sorted(self.app.season.phases, key=lambda p: p.start)
        today = self.today
        if not phases:
            return (
                "There is no year plan yet",
                "A season plan (season.yaml) tells your team what to work towards. Without one it has "
                "nothing to plan from.",
            )
        now = self.app.season.phase_at(today)
        if now:
            return f"{now.name}, until {now.end.day} {now.end:%B}", words.plain(now.goal)
        following = next((p for p in phases if p.start > today), None)
        if following:
            starts = f"{following.start.day} {following.start:%B}"
            then = f"Then: {following.name}. {words.plain(following.goal)}"
            return f"A quiet time until {starts}", then.strip()
        last = max(p.end for p in phases)
        return (
            f"The plan ended on {last.day} {last:%B %Y}",
            "Nothing new is planned any more. Add the next phases to season.yaml, or run the interview "
            "again.",
        )

    def ahead(self, session: Session) -> dict[str, list[Card]]:
        """Every dated message from today on, grouped by day."""
        statuses = [*GOING, ItemStatus.PENDING_APPROVAL, *WRITING, ItemStatus.NEEDS_ATTENTION]
        out: dict[str, list[Card]] = {}
        for item in list_items(session, statuses=statuses, limit=500):
            d = to_local(item.scheduled_for, self.app.tz).date()
            if d >= self.today and item.kind != ActionKind.RETENTION_MESSAGE.value:
                out.setdefault(words.day(d, self.today), []).append(self.card(item))
        return out

    def programs(self, session: Session) -> list[dict[str, Any]]:
        """The messages the product sends on its own, by program, with how far each has come."""
        rows = session.scalars(
            select(ItemRow)
            .where(
                ItemRow.kind == ActionKind.RETENTION_MESSAGE.value,
                ItemRow.status.not_in([ItemStatus.CANCELLED.value, ItemStatus.REJECTED.value]),
            )
            .order_by(ItemRow.created_at)
        )
        cards: dict[tuple[str, str], Card] = {}
        for item in rows:
            if spec := self._spec(item):
                cards[spec.key, item.language] = self.card(item)
        out = []
        for program in self.app.retention.programs:
            audience = self.app.retention.audiences.get(program.audience)
            keys = [f"{program.id}/{m.id}" for m in program.messages]
            out.append(
                {
                    "program": program,
                    "to": (audience.name if audience else "") or program.audience,
                    "what": words.PRODUCT_MESSAGES.get(program.channel, "Message from your product"),
                    "cards": [card for (key, _), card in cards.items() if key in keys],
                }
            )
        return out

    # ------------------------------------------------------------------ results

    def results(self, session: Session, days: int) -> dict[str, Any]:
        end = self.today
        start = end - timedelta(days=days - 1)
        measured = results(session, self.cfg, self.app.tz, self.app.season.campaign, start=start, end=end)
        numbers = summarize(session, end=end, days=days, max_dims=20, exclude_sources=[STATS_SOURCE])
        start_utc = local_to_utc(datetime.combine(start, datetime.min.time()), self.app.tz)
        sent = session.scalar(
            select(func.count())
            .select_from(ItemRow)
            .where(
                ItemRow.status.in_([s.value for s in SENT_STATUSES]),
                ItemRow.kind != ActionKind.RETENTION_MESSAGE.value,
                ItemRow.published_at >= start_utc,
            )
        )
        return {
            "measured": measured,
            "bars": (bars := self._bars(measured)),
            "ours": sum(b.value for b in bars if b.ours),
            "numbers": {k: v for k, v in numbers.items() if k != measured.conversion_metric},
            "sent": sent or 0,
            "reports": list(
                session.scalars(select(ReportRow).order_by(ReportRow.created_at.desc()).limit(30))
            ),
            "sources": [name for name, s in self.cfg.signals.sources.items() if s.enabled],
        }

    def _bars(self, measured: Results) -> list[Bar]:
        ours = {conf.utm_source or name for name, conf in self.cfg.channels.items()} | {"outreach"}
        top = max([measured.untagged, *measured.by_channel.values()]) or 1
        bars = [
            Bar(
                name=words.NETWORKS.get(source, words.sentence(source)),
                value=value,
                width=round(100 * value / top, 1),
                ours=source in ours,
            )
            for source, value in measured.by_channel.items()
        ]
        if measured.untagged:
            width = round(100 * measured.untagged / top, 1)
            bars.append(Bar("Not known", measured.untagged, width, ours=False))
        return sorted(bars, key=lambda b: not b.ours)

    # ------------------------------------------------------------------ team

    def team(self, session: Session) -> list[Member]:
        schedule = self.cfg.schedule.model_dump()
        out = []
        for name, jobs, does in words.TEAM:
            duties = []
            for job in jobs:
                if job == "scout" and not self.cfg.scout.enabled:
                    continue
                if job == "signals" and not self.cfg.imports_signals():
                    continue  # there is nothing to collect from; the connections below say so
                last = session.scalars(
                    select(JobRunRow).where(JobRunRow.job == job).order_by(JobRunRow.id.desc()).limit(1)
                ).first()
                expr = schedule.get(job)
                running = bool(last and last.status == "running")
                stale = running and last is not None and last.started_at < datetime.now(UTC) - JOB_LEASE
                duties.append(
                    Duty(
                        job=job,
                        button=words.JOB_BUTTON[job],
                        schedule=words.schedule(expr) if self.on_timer else "",
                        next=self._next_run(expr),
                        last=(
                            "was interrupted"
                            if stale
                            else words.outcome(job, last.status, last.summary or {}, last.error)
                            if last
                            else ""
                        ),
                        last_when=self.moment(last.started_at) if last else "",
                        running=running and not stale,
                        failed=bool(last and (last.status == "error" or stale)),
                    )
                )
            if duties:
                out.append(Member(name=name, does=does, duties=duties))
        return out

    def _next_run(self, expr: str | None) -> str:
        if not expr or not self.on_timer:
            return ""
        trigger = CronTrigger.from_crontab(expr, timezone=self.cfg.project.timezone)
        when = trigger.get_next_fire_time(None, datetime.now(self.app.tz))
        return words.moment(when, self.app.tz, datetime.now(UTC)) if when else ""

    def connections(self) -> list[dict[str, Any]]:
        """What the team can reach, and what is still a trial run."""
        out: list[dict[str, Any]] = []
        for name, conf in self.cfg.enabled_channels().items():
            trial = self.is_trial(name)
            provider = conf.type.replace("_", " ").capitalize()
            reaches = {
                "email": "sends emails",
                "social": "publishes posts",
                "product": "receives approved message templates and sends them",
            }[conf.kind]
            state = f"{reaches}, through {provider}"
            if trial:
                state = "trial run: saved to a file, nobody gets it"
            elif self.by_hand(name):
                state = "your team writes, one of you posts"
            out.append({"name": words.place(self.cfg, name), "ok": not trial, "state": state})
        metric = metric_name(self.cfg.signals.conversion_metric)
        sources = [name for name, s in self.cfg.signals.sources.items() if s.enabled]
        out.append(
            {
                "name": f"Numbers ({metric})",
                "ok": bool(sources),
                "state": f"read from {words.join(sources)}"
                if sources
                else "not connected: the team cannot see what its messages bring",
            }
        )
        for provider_conf in self.cfg.llm.providers.values():
            offline = provider_conf.type == "fake"
            out.append(
                {
                    "name": "Language model",
                    "ok": not offline,
                    "state": "none: the texts are placeholders" if offline else provider_conf.model,
                }
            )
        return out

    def next_steps(self) -> str:
        """The checklist onboarding wrote into the project folder, for the Team page."""
        path = self.cfg.base_dir / NEXT_STEPS_FILE
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8")
        text = text.replace("- [ ] ", "- ☐ ").replace("- [x] ", "- ☑ ").replace("- [X] ", "- ☑ ")
        return text.split("\n", 1)[1] if text.startswith("# ") and "\n" in text else text

    def new_places(self, session: Session) -> int:
        return (
            session.scalar(select(func.count()).select_from(CandidateRow).where(CandidateRow.status == "new"))
            or 0
        )


def _lacks_a_picture(item: ItemRow) -> bool:
    report = report_of(item)
    return report is not None and report.lacks_a_picture


def _mailto(content: Content, text: str) -> str:
    """Opens the person's own mail program with the draft in it."""
    to = content.recipient or ""
    address = quote(to) if "@" in to and " " not in to else ""
    return f"mailto:{address}?subject={quote(content.subject or '')}&body={quote(text)}"
