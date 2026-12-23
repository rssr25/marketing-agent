"""The Checker: deterministic rules first (links, dates, length, placeholders, personal data, banned phrases,
media), then an optional model review for meaning. What the rules find blocks a message. What the model
objects to goes to the writer, and what is left of it to the person who decides: a model can be mistaken.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from marketing_agent.agents.base import context_block, public_brief, render_prompt, timing
from marketing_agent.app import App
from marketing_agent.channels.base import (
    NETWORKS,
    channel_max_length,
    channel_needs_media,
    channel_network,
    channel_takes_links,
)
from marketing_agent.clock import to_local
from marketing_agent.dates import extract_dates, wrong_weekdays
from marketing_agent.db import ItemRow
from marketing_agent.errors import LLMError
from marketing_agent.http import USER_AGENT, unreachable
from marketing_agent.languages import footer_words, imprint_needed, language_name
from marketing_agent.llm import complete_json
from marketing_agent.models import ActionKind, CheckReport, Content, Issue, Severity
from marketing_agent.pictures import (
    NoPicture,
    PictureFile,
    kind_of,
    limits_for,
    look_at,
    offered,
    refusal,
)
from marketing_agent.repository import report_of
from marketing_agent.retention import DIRECT_CHANNELS, VARIABLE, TemplateSpec, fill, spec_of, used_variables
from marketing_agent.text import shorten
from marketing_agent.utm import domain_matches, find_urls, host_of, strip_utm, untag_links
from marketing_agent.web import words

log = logging.getLogger(__name__)

# Many messages of one run hold the same link. After this long it is opened again: it may work by now.
LINK_MEMORY = timedelta(minutes=2)

# "todo" in small letters is everything in Spanish and Portuguese.
_PLACEHOLDER = re.compile(
    r"\b(?:TODO|TBD|TBA|FIXME|XXX)\b|\b(?i:lorem ipsum)\b|\{\{|\}\}"
    r"|\[(?:(?i:insert|your|link|name)[^\]]*|X+|N|…|\.{3}|_+|\?+|\s*)\](?!\()"
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\w)(?:\+|00)\d[\d\s/().-]{7,}\d")

BUILTIN_PHRASES: dict[str, list[str]] = {
    "en": [
        "in today's fast-paced world",
        "delve into",
        "unlock the power",
        "unleash",
        "game-changer",
        "game changer",
        "don't miss out",
        "embark on a journey",
        "look no further",
        "take it to the next level",
        "revolutionize",
        "ever-evolving",
        "seamless",
        "elevate your",
        "cutting-edge",
    ],
    "de": [
        "in der heutigen schnelllebigen welt",
        "tauchen sie ein",
        "taucht ein in",
        "entdecken sie die welt",
        "nicht verpassen",
        "revolutionär",
        "bahnbrechend",
        "auf das nächste level",
        "mehr als nur",
    ],
    "pt": ["no mundo acelerado de hoje", "não perca", "revolucionário", "mergulhe no mundo"],
}
MAX_HASHTAGS = 5
MAX_BUTTON_LABEL = 40
MAX_REMARK = 320  # characters of what the review says; some models think aloud in it


def _remark(text: str) -> str:
    """What the review says, cut after a sentence when it is too long."""
    text = " ".join(text.split())
    if len(text) <= MAX_REMARK:
        return text
    end = max(text.rfind(mark, 0, MAX_REMARK) for mark in (". ", "! ", "? "))
    return text[: end + 1] if end > 0 else shorten(text, MAX_REMARK, " ") + "…"


def _letters(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def _strings(value: Any) -> Iterator[str]:
    """Every text in what a model was given."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for entry in value.values():
            yield from _strings(entry)
    elif isinstance(value, list):
        for entry in value:
            yield from _strings(entry)


def _stands_in(quote: str, draft: dict[str, Any]) -> bool:
    """Whether the draft holds the quoted words, wherever they are and whatever the quote leaves out ("…")."""
    said = _letters(" ".join(_strings(draft)))
    parts = [part for piece in re.split(r"…|\.{3}", quote) if (part := _letters(piece))]
    return bool(parts) and all(part in said for part in parts)


class Finding(BaseModel):
    """In the order a model fills it in: the words, the thinking, and only then the decision."""

    quote: str = Field(description="the words of the draft it is about, copied exactly")
    why: str = Field(description="what may be wrong with them, and what your facts, the day or the rule say")
    severity: Literal["error", "warning", "none"] = Field(description="what follows from why")
    code: str = ""
    message: str = Field(
        default="", description="one or two short sentences for the people who read it; empty for none"
    )


class ReviewOutput(BaseModel):
    issues: list[Finding] = Field(default_factory=list)


class Checker:
    def __init__(self, app: App) -> None:
        self.app = app
        self.cfg = app.cfg
        self._links: dict[str, tuple[datetime, Issue | None]] = {}

    # ------------------------------------------------------------------ public

    def check(
        self,
        item: ItemRow,
        content: Content,
        *,
        use_llm: bool | None = None,
        verify_links: bool | None = None,
    ) -> CheckReport:
        issues = self.rules(
            item, content, verify_links=self.cfg.checks.verify_links if verify_links is None else verify_links
        )
        run_llm = self.cfg.checks.llm_review if use_llm is None else use_llm
        # Not while the writer has to change it anyway. What only a person can put right does not wait for it.
        if run_llm and not any(i.severity == Severity.ERROR and i.fixable for i in issues):
            issues += self.llm_review(item, content)
        return CheckReport(
            issues=issues, checked_at=self.app.clock.now(), content_hash=content.canonical_hash()
        )

    def check_picture(self, item: ItemRow, content: Content) -> CheckReport:
        """Check a message of which only the picture changed. The rules run again; what the model said about
        the text stays, unless it had not read it yet because the writer still had something to put right."""
        before = report_of(item)
        if before is None or any(i.fixable for i in before.blocking):
            return self.check(item, content)
        issues = self.rules(item, content, verify_links=self.cfg.checks.verify_links)
        issues += [i for i in before.issues if i.source == "llm"]
        return CheckReport(
            issues=issues, checked_at=self.app.clock.now(), content_hash=content.canonical_hash()
        )

    # ------------------------------------------------------------------ rules

    def rules(self, item: ItemRow, content: Content, *, verify_links: bool) -> list[Issue]:
        kind = ActionKind(item.kind)
        issues: list[Issue] = []
        text_parts = [
            content.subject or "",
            content.preheader or "",
            content.headline or "",
            content.body,
            content.cta_label or "",
            content.sign_off or "",
            content.footer_note or "",
        ]
        full_text = "\n".join(part for part in text_parts if part)

        def err(code: str, message: str, *, fixable: bool = True) -> None:
            issues.append(Issue(code=code, severity=Severity.ERROR, message=message, fixable=fixable))

        def warn(code: str, message: str) -> None:
            issues.append(Issue(code=code, severity=Severity.WARNING, message=message))

        if not content.body.strip():
            err("empty", "It has no text.")

        if kind == ActionKind.RETENTION_MESSAGE:
            spec = spec_of(item.brief)
            if spec is None:
                err("template", "The program it belongs to is gone. Plan it again.", fixable=False)
                return issues
            self._template_rules(spec, content, full_text, err, warn)
            # The other checks read the text without its variables: their example values are invented.
            full_text = VARIABLE.sub("…", full_text)

        # Length and structure per channel.
        network = channel_network(self.cfg, item.channel) if item.channel in self.cfg.channels else None
        place = NETWORKS.get(network or "", item.channel)
        if kind == ActionKind.SOCIAL_POST:
            limit = channel_max_length(self.cfg, item.channel) or 3000
            length = len(content.social_text())
            if length > limit:
                err("too_long", f"The post has {length:,} characters; {place} takes {limit:,}.")
            if len(content.hashtags) > MAX_HASHTAGS:
                warn("hashtags", f"It has {len(content.hashtags)} hashtags. {MAX_HASHTAGS} are plenty.")
            if re.search(r"\*\*|__|^#{1,6}\s", content.body, re.MULTILINE):
                warn("markdown", "It uses Markdown signs such as ** or #. A post shows them as they are.")
        if kind in (ActionKind.EMAIL_CAMPAIGN, ActionKind.OUTREACH):
            subject = (content.subject or "").strip()
            limit = self.cfg.checks.email_subject_max
            if not subject:
                err("subject_missing", "The email has no subject.")
            elif len(subject) > limit:
                warn("subject_long", f"The subject has {len(subject)} characters; the limit is {limit}.")
        template = spec_of(item.brief) if kind == ActionKind.RETENTION_MESSAGE else None
        if kind == ActionKind.EMAIL_CAMPAIGN or (template is not None and template.channel == "email"):
            org = self.app.kb.facts.organization
            needed = ["address"]
            if imprint_needed(self.cfg.project.timezone, item.language):
                needed.append("imprint_url")
            missing = [f"organization.{name}" for name in needed if not getattr(org, name)]
            if footer_words(item.language, self.cfg.brand.footer) is None:
                tongue = language_name(item.language)
                err(
                    "footer_language",
                    f"The foot of an email has no words in {tongue} yet. Add them under "
                    f"brand.footer.{item.language} in config.yaml (docs/configuration.md).",
                    fixable=False,
                )
            if missing:
                err(
                    "footer_facts",
                    f"Every email has to say who sends it. Add {' and '.join(missing)} to facts.yaml.",
                    fixable=False,
                )

        # Placeholders.
        for match in _PLACEHOLDER.finditer(full_text):
            err("placeholder", f"There is unfinished text in it: {match.group(0)!r}.")
            break

        # Links.
        allowed = [d.lower() for d in self.cfg.checks.allowed_link_domains]
        known = {strip_utm(u).rstrip("/") for u in self.app.kb.known_urls()}
        # Without the tags we put on them, which differ from message to message: the page is the same.
        urls = sorted({untag_links(url) for url in [*find_urls(full_text), content.cta_url or ""] if url})
        links = item.channel not in self.cfg.channels or channel_takes_links(self.cfg, item.channel)
        if urls and not links:
            err(
                "dead_link",
                f"Nobody can tap a link in a post on {place}. Take {urls[0]} out and send people to the link "
                "in your profile.",
            )
        for url in urls if links else []:
            if not (domain_matches(host_of(url), allowed) or strip_utm(url).rstrip("/") in known):
                err(
                    "unknown_link",
                    f"It links to {url}, which is neither in your facts nor on a site you allow.",
                )
                continue
            if url.startswith("http://"):
                warn("insecure_link", f"This link is not encrypted; use https: {url}")
            if verify_links:
                problem = self._verify(url)
                if problem:
                    issues.append(problem)
        cta = self.app.kb.link((item.brief or {}).get("cta_link"))
        if cta and links and strip_utm(cta).rstrip("/") not in {strip_utm(u).rstrip("/") for u in urls}:
            warn("cta_missing", f"The link it should lead to is missing: {cta}")
        if content.cta_url and not (content.cta_label or "").strip():
            warn(
                "button_label", "The button has no label. Say in a few words what happens when it is pressed."
            )
        elif len(content.cta_label or "") > MAX_BUTTON_LABEL:
            warn(
                "button_label",
                f"The button's label has {len(content.cta_label or '')} characters. Keep it under "
                f"{MAX_BUTTON_LABEL}.",
            )

        # Dates must come from the project's own files: its knowledge base, or a moment of its plan.
        ref = to_local(item.scheduled_for, self.app.tz).date()
        allowed_dates = self.app.kb.known_dates() | {m.date for m in self.app.season.moments} | {ref}
        allowed_dates |= {value for _, value in extract_dates(self.app.kb.prose(), ref)}
        readings = defaultdict(list)
        for phrase, value in extract_dates(full_text, ref):
            readings[phrase].append(value)
        for phrase, values in readings.items():
            if not allowed_dates.intersection(values):
                value = values[0]
                meant = "" if str(value.year) in phrase else f" ({value.day} {value:%B %Y})"
                message = f"It says {phrase!r}{meant}, a date that is neither in your facts nor in your plan."
                if self.cfg.checks.allow_unknown_dates:
                    warn("unknown_date", message)
                else:
                    err("unknown_date", message)

        for number in self.app.kb.gives_away(full_text):
            err("internal_number", f"It says {number}. Only your team knows that: your facts do not hold it.")

        for phrase, value in wrong_weekdays(full_text, ref):
            err("wrong_weekday", f"It says {phrase!r}, but {value.day} {value:%B %Y} is a {value:%A}.")

        # Personal data in public posts and in templates that go to many people.
        if kind in (ActionKind.SOCIAL_POST, ActionKind.RETENTION_MESSAGE):
            contact = (self.app.kb.facts.organization.contact_email or "").lower()
            for address in _EMAIL.findall(full_text):
                if address.lower() != contact:
                    err("personal_data", f"Many people read this, and it shows an email address: {address}")
            if _PHONE.search(full_text):
                warn("phone_number", "It seems to contain a phone number.")

        # Generic phrasing.
        phrases = list(self.cfg.checks.banned_phrases)
        if self.cfg.checks.builtin_style_rules:
            phrases += BUILTIN_PHRASES.get(item.language, []) + BUILTIN_PHRASES["en"]
        lowered = full_text.lower()
        severity = Severity(self.cfg.checks.banned_phrase_severity)
        for phrase in dict.fromkeys(p.lower() for p in phrases):
            if phrase and phrase in lowered:
                issues.append(
                    Issue(code="banned_phrase", severity=severity, message=f"Avoid the phrase {phrase!r}.")
                )
        if self.cfg.checks.builtin_style_rules and full_text.count("!") > 2:
            warn("exclamations", f"It has {full_text.count('!')} exclamation marks. One is plenty.")

        # Media.
        limits = limits_for(self.cfg, item.kind, item.channel)
        for media in content.media:
            if media.asset_id and self.app.kb.asset(media.asset_id) is None:
                err("unknown_asset", f"The image {media.asset_id} is not in your library (assets.yaml).")
            picture = PictureFile(kind_of(media.url))
            if not media.url.startswith("https://"):
                err("media_url", f"Images have to come over https: {media.url}")
            elif verify_links:
                try:
                    picture = look_at(media.url)
                except NoPicture as exc:
                    err("broken_picture", str(exc))
                except httpx.HTTPError as exc:
                    warn("picture_unverified", words.full(unreachable(media.url, exc)))
            if refused := refusal(picture, limits):
                name = media.url.split("?", 1)[0].rsplit("/", 1)[-1] or media.url
                err("wrong_picture", f"{name}: {refused}.")
            if not media.alt:
                warn("alt_text", "An image has no description for people who cannot see it.")
        if (
            item.channel in self.cfg.channels
            and channel_needs_media(self.cfg, item.channel)
            and not content.media
        ):
            err(
                "media_required",
                f"{place} takes no post without a picture.",
                fixable=bool(offered(self.app, item)),
            )
        return issues

    def _template_rules(
        self,
        spec: TemplateSpec,
        content: Content,
        text: str,
        err: Callable[..., None],
        warn: Callable[[str, str], None],
    ) -> None:
        if spec.minors and spec.channel in DIRECT_CHANNELS:
            err(
                "minors",
                f"There are children under 16 among {spec.audience_name or spec.audience}. Only messages "
                "inside the product may go to them: no email, push or SMS.",
                fixable=False,
            )
        declared = spec.variable_names()
        unknown = [name for name in used_variables(text) if name not in declared]
        if unknown:
            offer = f"only {', '.join(declared)}" if declared else "nothing: this program has no variables"
            err(
                "unknown_variable",
                f"Your product cannot fill in {', '.join(unknown)}. It fills in {offer}.",
            )
        title = fill(content.subject or "", spec)
        body = fill(content.body, spec)
        if spec.channel == "email" and not title.strip():
            err("subject_missing", "The email has no subject.")
        if spec.channel == "sms" and title.strip():
            err("title", "An SMS has no title. Put everything into the text.")
        if spec.max_title and len(title) > spec.max_title:
            err(
                "too_long",
                f"The title has {len(title)} characters with the examples filled in; the limit is "
                f"{spec.max_title}.",
            )
        if spec.max_body and len(body) > spec.max_body:
            err(
                "too_long",
                f"The text has {len(body)} characters with the examples filled in; the limit is "
                f"{spec.max_body}.",
            )
        if spec.channel != "email" and re.search(r"\*\*|__|^#{1,6}\s|\]\(", content.body, re.MULTILINE):
            warn("markdown", "It uses Markdown signs such as ** or #. This message shows them as they are.")

    def _verify(self, url: str) -> Issue | None:
        now = self.app.clock.now()
        if url in self._links:
            opened, known = self._links[url]
            if now - opened < LINK_MEMORY:
                return known
        result: Issue | None = None
        try:
            with httpx.Client(
                timeout=8.0, follow_redirects=True, headers={"User-Agent": USER_AGENT}
            ) as client:
                response = client.head(url)
                if response.status_code in (403, 405, 501):
                    response = client.get(url)
                if response.status_code >= 400:
                    result = Issue(
                        code="broken_link",
                        severity=Severity.ERROR,
                        message=f"This link does not work (HTTP {response.status_code}): {url}",
                    )
        except httpx.HTTPError as exc:
            result = Issue(
                code="link_unverified",
                severity=Severity.WARNING,
                message=words.full(unreachable(url, exc)),
            )
        self._links[url] = (now, result)
        return result

    # ------------------------------------------------------------------ model review

    def llm_review(self, item: ItemRow, content: Content) -> list[Issue]:
        network = channel_network(self.cfg, item.channel) if item.channel in self.cfg.channels else None
        draft = {
            part: untag_links(said) if isinstance(said, str) else said
            for part, said in content.model_dump(mode="json", exclude={"picture_idea"}).items()
        }
        system = render_prompt(
            "checker",
            kind=item.kind,
            place=NETWORKS.get(network or "", item.channel),
            links=item.channel not in self.cfg.channels or channel_takes_links(self.cfg, item.channel),
            goes_out=item.kind != ActionKind.RETENTION_MESSAGE.value,
            product=self.app.kb.facts.product.name,
            language_name=language_name(item.language),
            voice=self.app.kb.voice_for(item.language),
            knowledge=self.app.kb.prompt_context(),
        )
        audience_desc = ""
        conf = self.cfg.channels.get(item.channel)
        if conf and item.audience and item.audience in conf.audiences:
            audience_desc = conf.audiences[item.audience].description
        template = item.kind == ActionKind.RETENTION_MESSAGE.value  # goes out on many days
        when = {} if template else timing(self.app.kb, to_local(item.scheduled_for, self.app.tz))
        user = context_block(
            {
                "item": {
                    "kind": item.kind,
                    "channel": item.channel,
                    "audience": item.audience,
                    "audience_description": audience_desc,
                    "language": item.language,
                    "brief": public_brief(item.brief),
                    **when,
                },
                "plan_dates": {m.date.isoformat(): m.title for m in self.app.season.moments},
                "draft": draft,
            }
        )
        try:
            review = complete_json(
                self.app.llm.for_role("checker"), system=system, user=user, schema=ReviewOutput
            )
        except LLMError as exc:
            log.warning("checker model review failed for %s: %s", item.id, exc)
            return [
                Issue(
                    code="review_unavailable",
                    severity=Severity.WARNING,
                    source="llm",
                    message="The check for meaning could not run. Read this draft with extra care.",
                )
            ]
        issues = []
        for found in review.issues:
            if found.severity == "none":
                continue
            # An objection to words the draft does not hold is no reason to write it again.
            certain = found.severity == "error" and _stands_in(found.quote, draft)
            issues.append(
                Issue(
                    code=found.code or "style",
                    severity=Severity.ERROR if certain else Severity.WARNING,
                    message=_remark(found.message or found.why),
                    source="llm",
                )
            )
        return issues
