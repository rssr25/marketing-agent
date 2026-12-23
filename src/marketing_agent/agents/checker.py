"""The Checker: deterministic rules first (links, dates, length, placeholders, personal data, banned phrases,
media), then an optional model review for meaning. Errors block approval; warnings are shown to the approver.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import date
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from marketing_agent.agents.base import context_block, render_prompt
from marketing_agent.app import App
from marketing_agent.channels.base import NETWORKS, channel_max_length, channel_needs_media, channel_network
from marketing_agent.clock import to_local
from marketing_agent.db import ItemRow
from marketing_agent.errors import LLMError
from marketing_agent.http import USER_AGENT
from marketing_agent.languages import footer_words, imprint_needed, language_name, month_numbers
from marketing_agent.llm import complete_json
from marketing_agent.models import ActionKind, CheckReport, Content, Issue, Severity
from marketing_agent.retention import DIRECT_CHANNELS, VARIABLE, TemplateSpec, fill, spec_of, used_variables
from marketing_agent.utm import domain_matches, find_urls, host_of, strip_utm

log = logging.getLogger(__name__)

MONTHS = month_numbers() | {"jän": 1, "jänner": 1, "maerz": 3, "marco": 3, "sept": 9}
for _abbreviations in (
    "jan feb mar apr may jun jul aug sep oct nov dec",
    "jan feb mär apr mai jun jul aug sep okt nov dez",
):
    for _i, _name in enumerate(_abbreviations.split(), 1):
        MONTHS.setdefault(_name, _i)

_MONTH_ALT = "|".join(sorted((re.escape(m) for m in MONTHS), key=len, reverse=True))
_ISO = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_DOTTED = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})?(?![\d])")
# 24/12/2027 in most of the world, 12/24/2027 in the USA. Without the year it could be 24/7.
_SLASHED = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{4})(?![\d/])")
_DAY_MONTH = re.compile(
    rf"(?<!\d)(\d{{1,2}})\.?\s*(?:de\s+)?({_MONTH_ALT})\b\.?(?:\s+(?:de\s+)?(\d{{4}}))?", re.IGNORECASE
)
_MONTH_DAY = re.compile(
    rf"\b({_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(\d{{4}}))?", re.IGNORECASE
)

_PLACEHOLDER = re.compile(
    r"\b(TODO|TBD|TBA|FIXME|XXX|lorem ipsum)\b|\[(insert|your|link|name)[^\]]*\]|\{\{|\}\}", re.IGNORECASE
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


class LLMIssue(BaseModel):
    code: str
    severity: Literal["error", "warning"]
    message: str


class ReviewOutput(BaseModel):
    issues: list[LLMIssue] = Field(default_factory=list)


def _infer_year(month: int, day: int, ref: date) -> date | None:
    """Dates without a year usually point ahead (an upcoming event) or slightly back (a thank-you)."""
    try:
        candidate = date(ref.year, month, day)
    except ValueError:
        return None
    try:
        if (ref - candidate).days > 60:
            candidate = candidate.replace(year=ref.year + 1)
        elif (candidate - ref).days > 300:
            candidate = candidate.replace(year=ref.year - 1)
    except ValueError:  # 29 February
        return None
    return candidate


def _make_date(year: str | None, month: int, day: int, ref: date) -> date | None:
    if year:
        y = int(year)
        if y < 100:
            y += 2000
        try:
            return date(y, month, day)
        except ValueError:
            return None
    return _infer_year(month, day, ref)


def extract_dates(text: str, ref: date) -> list[tuple[str, date]]:
    """Find dates written as 2027-12-01, 01.12.2027, 1.12., 1. Dezember, December 1st, 1 de dezembro, ...
    A date that can be read in two ways, as 5/6/2027, is there twice."""
    found: list[tuple[str, date]] = []
    taken: list[tuple[int, int]] = []

    def add(match: re.Match[str], *readings: date | None) -> None:
        values = [value for value in readings if value is not None]
        if not values or any(s <= match.start() < e for s, e in taken):
            return
        taken.append((match.start(), match.end()))
        found.extend((match.group(0).strip(), value) for value in dict.fromkeys(values))

    for m in _ISO.finditer(text):
        try:
            add(m, date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            continue
    for m in _SLASHED.finditer(text):
        one, other, year = int(m.group(1)), int(m.group(2)), m.group(3)
        add(m, _make_date(year, other, one, ref), _make_date(year, one, other, ref))
    for m in _DAY_MONTH.finditer(text):
        add(m, _make_date(m.group(3), MONTHS[m.group(2).lower()], int(m.group(1)), ref))
    for m in _MONTH_DAY.finditer(text):
        add(m, _make_date(m.group(3), MONTHS[m.group(1).lower()], int(m.group(2)), ref))
    for m in _DOTTED.finditer(text):
        day, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            add(m, _make_date(m.group(3), month, day, ref))
    return found


class Checker:
    def __init__(self, app: App) -> None:
        self.app = app
        self.cfg = app.cfg
        self._link_cache: dict[str, Issue | None] = {}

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
        if run_llm and not any(i.severity == Severity.ERROR for i in issues):
            issues += self.llm_review(item, content)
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
        urls = sorted(set(find_urls(full_text)) | ({content.cta_url} if content.cta_url else set()))
        for url in urls:
            bare = strip_utm(url).rstrip("/")
            if not (domain_matches(host_of(url), allowed) or bare in known):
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
        if cta and strip_utm(cta).rstrip("/") not in {strip_utm(u).rstrip("/") for u in urls}:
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
        readings: dict[str, list[date]] = {}
        for phrase, value in extract_dates(full_text, ref):
            readings.setdefault(phrase, []).append(value)
        for phrase, values in readings.items():
            if not allowed_dates.intersection(values):
                value = values[0]
                meant = "" if str(value.year) in phrase else f" ({value.day} {value:%B %Y})"
                message = f"It says {phrase!r}{meant}, a date that is neither in your facts nor in your plan."
                if self.cfg.checks.allow_unknown_dates:
                    warn("unknown_date", message)
                else:
                    err("unknown_date", message)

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
        for media in content.media:
            if media.asset_id and self.app.kb.asset(media.asset_id) is None:
                err("unknown_asset", f"The image {media.asset_id} is not in your library (assets.yaml).")
            if not media.url.startswith("https://"):
                err("media_url", f"Images have to come over https: {media.url}")
            if not media.alt:
                warn("alt_text", "An image has no description for people who cannot see it.")
        if (
            item.channel in self.cfg.channels
            and channel_needs_media(self.cfg, item.channel)
            and not content.media
        ):
            available = self.app.kb.assets_for(item.channel)
            err(
                "media_required",
                f"{place} takes no post without an image."
                + (
                    "" if available else f" Your library (knowledge/assets.yaml) has none for {item.channel}."
                ),
                fixable=bool(available),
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
        if url in self._link_cache:
            return self._link_cache[url]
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
                message=f"Could not open {url} to check it ({exc.__class__.__name__}).",
            )
        self._link_cache[url] = result
        return result

    # ------------------------------------------------------------------ model review

    def llm_review(self, item: ItemRow, content: Content) -> list[Issue]:
        system = render_prompt(
            "checker",
            product=self.app.kb.facts.product.name,
            language_name=language_name(item.language),
            voice=self.app.kb.voice_for(item.language),
            knowledge=self.app.kb.prompt_context(),
        )
        audience_desc = ""
        conf = self.cfg.channels.get(item.channel)
        if conf and item.audience and item.audience in conf.audiences:
            audience_desc = conf.audiences[item.audience].description
        user = context_block(
            {
                "item": {
                    "kind": item.kind,
                    "channel": item.channel,
                    "audience": item.audience,
                    "audience_description": audience_desc,
                    "language": item.language,
                    "brief": item.brief,
                },
                "plan_dates": {m.date.isoformat(): m.title for m in self.app.season.moments},
                "draft": content.model_dump(mode="json"),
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
        return [
            Issue(code=i.code, severity=Severity(i.severity), message=i.message, source="llm")
            for i in review.issues
        ]
