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

from marketing_agent.agents.base import context_block, language_name, render_prompt
from marketing_agent.app import App
from marketing_agent.channels.base import channel_max_length, channel_needs_media, channel_network
from marketing_agent.clock import to_local
from marketing_agent.db import ItemRow
from marketing_agent.errors import LLMError
from marketing_agent.http import USER_AGENT
from marketing_agent.llm import complete_json
from marketing_agent.models import ActionKind, CheckReport, Content, Issue, Severity
from marketing_agent.retention import DIRECT_CHANNELS, VARIABLE, TemplateSpec, fill, spec_of, used_variables
from marketing_agent.utm import domain_matches, find_urls, host_of, strip_utm

log = logging.getLogger(__name__)

MONTHS: dict[str, int] = {}
for _names in (
    "january february march april may june july august september october november december",
    "januar februar märz april mai juni juli august september oktober november dezember",
    "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro",
    "janvier février mars avril mai juin juillet août septembre octobre novembre décembre",
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre",
):
    for _i, _n in enumerate(_names.split(), start=1):
        MONTHS.setdefault(_n, _i)
MONTHS.update({"jän": 1, "jänner": 1, "maerz": 3, "marco": 3, "sept": 9})
for _abbr, _i in {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "okt": 10,
    "nov": 11,
    "dec": 12,
    "dez": 12,
}.items():
    MONTHS.setdefault(_abbr, _i)

_MONTH_ALT = "|".join(sorted((re.escape(m) for m in MONTHS), key=len, reverse=True))
_ISO = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_DOTTED = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})?(?![\d])")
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
    """Find dates written as 2027-12-01, 01.12.2027, 1.12., 1. Dezember, December 1st, 1 de dezembro, ..."""
    found: list[tuple[str, date]] = []
    taken: list[tuple[int, int]] = []

    def add(match: re.Match[str], value: date | None) -> None:
        if value is None or any(s <= match.start() < e for s, e in taken):
            return
        taken.append((match.start(), match.end()))
        found.append((match.group(0).strip(), value))

    for m in _ISO.finditer(text):
        try:
            add(m, date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            continue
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
            content.footer_note or "",
        ]
        full_text = "\n".join(part for part in text_parts if part)

        def err(code: str, message: str, *, fixable: bool = True) -> None:
            issues.append(Issue(code=code, severity=Severity.ERROR, message=message, fixable=fixable))

        def warn(code: str, message: str) -> None:
            issues.append(Issue(code=code, severity=Severity.WARNING, message=message))

        if not content.body.strip():
            err("empty", "the draft has no text")

        if kind == ActionKind.RETENTION_MESSAGE:
            spec = spec_of(item.brief)
            if spec is None:
                err("template", "this retention message has lost its program; plan it again", fixable=False)
                return issues
            self._template_rules(spec, content, full_text, err, warn)
            # The other checks read the text without its variables: their example values are invented.
            full_text = VARIABLE.sub("…", full_text)

        # Length and structure per channel.
        if kind == ActionKind.SOCIAL_POST:
            limit = channel_max_length(self.cfg, item.channel) or 3000
            length = len(content.social_text())
            if length > limit:
                err("too_long", f"post is {length} characters; {item.channel} allows {limit}")
            if len(content.hashtags) > MAX_HASHTAGS:
                warn("hashtags", f"{len(content.hashtags)} hashtags; keep it to {MAX_HASHTAGS} or fewer")
            if re.search(r"\*\*|__|^#{1,6}\s", content.body, re.MULTILINE):
                warn("markdown", "social posts are plain text; Markdown symbols will show literally")
        if kind in (ActionKind.EMAIL_CAMPAIGN, ActionKind.OUTREACH):
            subject = (content.subject or "").strip()
            if not subject:
                err("subject_missing", "email needs a subject")
            elif len(subject) > self.cfg.checks.email_subject_max:
                warn(
                    "subject_long",
                    f"subject is {len(subject)} characters (limit {self.cfg.checks.email_subject_max})",
                )
        template = spec_of(item.brief) if kind == ActionKind.RETENTION_MESSAGE else None
        if kind == ActionKind.EMAIL_CAMPAIGN or (template is not None and template.channel == "email"):
            org = self.app.kb.facts.organization
            if not org.imprint_url or not org.address:
                err(
                    "footer_facts",
                    "facts.yaml needs organization.imprint_url and organization.address for the email footer",
                    fixable=False,
                )

        # Placeholders.
        for match in _PLACEHOLDER.finditer(full_text):
            err("placeholder", f"unfinished text: {match.group(0)!r}")
            break

        # Links.
        allowed = [d.lower() for d in self.cfg.checks.allowed_link_domains]
        known = {strip_utm(u).rstrip("/") for u in self.app.kb.known_urls()}
        urls = sorted(set(find_urls(full_text)) | ({content.cta_url} if content.cta_url else set()))
        for url in urls:
            bare = strip_utm(url).rstrip("/")
            if not (domain_matches(host_of(url), allowed) or bare in known):
                err("unknown_link", f"link not in the knowledge base or allowed domains: {url}")
                continue
            if url.startswith("http://"):
                warn("insecure_link", f"use https: {url}")
            if verify_links:
                problem = self._verify(url)
                if problem:
                    issues.append(problem)
        cta = self.app.kb.link((item.brief or {}).get("cta_link"))
        if cta and strip_utm(cta).rstrip("/") not in {strip_utm(u).rstrip("/") for u in urls}:
            warn("cta_missing", f"the call-to-action link is missing: {cta}")
        if content.cta_url and not (content.cta_label or "").strip():
            warn(
                "button_label", "the button has no label: say in a few words what happens when it is pressed"
            )
        elif len(content.cta_label or "") > MAX_BUTTON_LABEL:
            warn(
                "button_label",
                f"the button label has {len(content.cta_label or '')} characters; keep it under "
                f"{MAX_BUTTON_LABEL}",
            )

        # Dates must come from the facts (or be the publish date / the moment's date).
        ref = to_local(item.scheduled_for, self.app.tz).date()
        allowed_dates = set(self.app.kb.known_dates()) | {ref}
        moment_ref = (item.brief or {}).get("ref")
        for moment in self.app.season.moments:
            if moment.id == moment_ref:
                allowed_dates.add(moment.date)
        for phrase, value in extract_dates(full_text, ref):
            if value not in allowed_dates:
                message = f"date {phrase!r} ({value.isoformat()}) is not in facts.yaml"
                if self.cfg.checks.allow_unknown_dates:
                    warn("unknown_date", message)
                else:
                    err("unknown_date", message)

        # Personal data in public posts and in templates that go to many people.
        if kind in (ActionKind.SOCIAL_POST, ActionKind.RETENTION_MESSAGE):
            contact = (self.app.kb.facts.organization.contact_email or "").lower()
            for address in _EMAIL.findall(full_text):
                if address.lower() != contact:
                    err("personal_data", f"email address in a text that many people read: {address}")
            if _PHONE.search(full_text):
                warn("phone_number", "the text contains what looks like a phone number")

        # Generic phrasing.
        phrases = list(self.cfg.checks.banned_phrases)
        if self.cfg.checks.builtin_style_rules:
            phrases += BUILTIN_PHRASES.get(item.language, []) + BUILTIN_PHRASES["en"]
        lowered = full_text.lower()
        severity = Severity(self.cfg.checks.banned_phrase_severity)
        for phrase in dict.fromkeys(p.lower() for p in phrases):
            if phrase and phrase in lowered:
                issues.append(
                    Issue(code="banned_phrase", severity=severity, message=f"avoid the phrase {phrase!r}")
                )
        if self.cfg.checks.builtin_style_rules and full_text.count("!") > 2:
            warn("exclamations", f"{full_text.count('!')} exclamation marks; one is plenty")

        # Media.
        for media in content.media:
            if media.asset_id and self.app.kb.asset(media.asset_id) is None:
                err("unknown_asset", f"asset {media.asset_id} is not in assets.yaml")
            if not media.url.startswith("https://"):
                err("media_url", f"media must be served over https: {media.url}")
            if not media.alt:
                warn("alt_text", "an image has no alt text")
        if (
            item.channel in self.cfg.channels
            and channel_needs_media(self.cfg, item.channel)
            and not content.media
        ):
            available = self.app.kb.assets_for(item.channel)
            err(
                "media_required",
                f"{channel_network(self.cfg, item.channel)} posts need an image from the asset library"
                + ("" if available else f"; knowledge/assets.yaml has none for {item.channel}"),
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
                f"{spec.channel} to {spec.audience}, an audience with children under 16: only in_app "
                "may go to them",
                fixable=False,
            )
        declared = spec.variable_names()
        unknown = [name for name in used_variables(text) if name not in declared]
        if unknown:
            offer = ", ".join(declared) if declared else "none: this program has no variables"
            err(
                "unknown_variable",
                f"the product cannot fill {', '.join(unknown)}; the variables it fills are {offer}",
            )
        title = fill(content.subject or "", spec)
        body = fill(content.body, spec)
        if spec.channel == "email" and not title.strip():
            err("subject_missing", "email needs a subject")
        if spec.channel == "sms" and title.strip():
            err("title", "an SMS has no title; put everything into the text")
        if spec.max_title and len(title) > spec.max_title:
            err(
                "too_long",
                f"title is {len(title)} characters with the examples filled in; at most {spec.max_title}",
            )
        if spec.max_body and len(body) > spec.max_body:
            err(
                "too_long",
                f"text is {len(body)} characters with the examples filled in; at most {spec.max_body}",
            )
        if spec.channel != "email" and re.search(r"\*\*|__|^#{1,6}\s|\]\(", content.body, re.MULTILINE):
            warn("markdown", f"{spec.channel} messages are plain text; Markdown symbols will show literally")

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
                        message=f"link returns HTTP {response.status_code}: {url}",
                    )
        except httpx.HTTPError as exc:
            result = Issue(
                code="link_unverified",
                severity=Severity.WARNING,
                message=f"could not reach {url} ({exc.__class__.__name__})",
            )
        self._link_cache[url] = result
        return result

    # ------------------------------------------------------------------ model review

    def llm_review(self, item: ItemRow, content: Content) -> list[Issue]:
        system = render_prompt(
            "checker",
            program=self.app.kb.facts.program.name,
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
                    message="the model review could not run; read this draft with extra care",
                )
            ]
        return [
            Issue(code=i.code, severity=Severity(i.severity), message=i.message, source="llm")
            for i in review.issues
        ]
