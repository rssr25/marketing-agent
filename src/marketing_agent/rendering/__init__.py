"""Turn approved content into what a provider sends: HTML + plain-text email, or a social post."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markdown_it import MarkdownIt

from marketing_agent.config import BrandConfig
from marketing_agent.knowledge import KnowledgeBase
from marketing_agent.languages import footer_words, right_to_left
from marketing_agent.models import Content, MediaRef
from marketing_agent.rendering.body import email_blocks, markdown_to_text
from marketing_agent.rendering.look import EmailLook, contrast

__all__ = [
    "EmailLook",
    "RenderedEmail",
    "SocialPost",
    "contrast",
    "footer_text",
    "letter_to_html",
    "markdown_to_text",
    "page_markdown_to_html",
    "render_email",
    "render_social",
]

_env = Environment(
    loader=FileSystemLoader(str(Path(__file__).parent)),
    autoescape=select_autoescape(["html", "j2"]),
    keep_trailing_newline=True,
)
# Keeps mail clients from showing the start of the body after the preheader in the inbox list.
_PREHEADER_SPACER = "&#847;&zwnj;&nbsp;" * 60
# html=False: raw HTML written by a model never reaches a page.
_md_page = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable("table")
_md_letter = MarkdownIt("commonmark", {"html": False, "breaks": True})


def footer_text(language: str, brand: BrandConfig) -> dict[str, str]:
    """The words around an email that no model writes: its footer, and the page behind 'unsubscribe'. An
    email in a language without them does not pass the check, so the English ones only stand in to look at."""
    return footer_words(language, brand.footer) or footer_words("en", {}) or {}


@dataclass
class RenderedEmail:
    subject: str
    preheader: str
    html: str
    text: str
    language: str

    def with_unsubscribe(self, placeholder: str, value: str) -> RenderedEmail:
        return RenderedEmail(
            subject=self.subject,
            preheader=self.preheader,
            html=self.html.replace(placeholder, value),
            text=self.text.replace(placeholder, value),
            language=self.language,
        )


@dataclass
class SocialPost:
    text: str
    language: str
    media: list[MediaRef] = field(default_factory=list)

    @property
    def ai_generated_media(self) -> bool:
        return any(m.ai_generated for m in self.media)


def letter_to_html(markdown: str) -> str:
    """A personal email the way a mail program shows it: links behind their words, line breaks kept."""
    return _md_letter.render(markdown or "")


def page_markdown_to_html(markdown: str) -> str:
    """Markdown for dashboard pages (reports, the onboarding plan), where tables are allowed."""
    return _md_page.render(markdown or "")


def render_email(
    content: Content,
    kb: KnowledgeBase,
    *,
    language: str,
    unsubscribe: str,
    audience_note: str = "",
    brand: BrandConfig | None = None,
) -> RenderedEmail:
    """Render with a mandatory footer: why the person gets it, unsubscribe, and who sends it.

    ``unsubscribe`` is the provider's merge tag (e.g. ``[[UNSUB_LINK_EN]]``, ``*|UNSUB|*``), a variable the
    product fills in (``{{ unsubscribe_url }}``) or a real URL. ``content.footer_note`` says why the person
    gets the email; without it the audience's description does.
    """
    org = kb.facts.organization
    brand = brand or BrandConfig()
    t = footer_text(language, brand)
    look = EmailLook.of(brand, kb.facts.product.name)
    note = content.footer_note or (f"{t['why']}: {audience_note}" if audience_note else "")
    cta_label = (content.cta_label or "").strip() if content.cta_url else ""
    html = _env.get_template("email_base.html.j2").render(
        language=language,
        direction="rtl" if right_to_left(language) else "ltr",
        subject=content.subject or "",
        preheader=content.preheader or "",
        spacer=_PREHEADER_SPACER,
        headline=content.headline or "",
        picture=content.media[0] if content.media else None,
        blocks=email_blocks(content.body, look),
        closing=email_blocks(content.sign_off or "", look),
        cta_label=cta_label,
        cta_url=content.cta_url or "",
        button_width=max(200, min(520, 10 * len(cta_label) + 64)),
        unsubscribe=unsubscribe,
        imprint_url=org.imprint_url,
        privacy_url=org.privacy_url,
        org_name=org.name,
        address_lines=(org.address or "").splitlines(),
        note=note,
        b=look,
        t=t,
    )
    lines = []
    if content.headline:
        lines += [content.headline, ""]
    lines.append(markdown_to_text(content.body))
    if cta_label:
        lines += ["", f"{cta_label}: {content.cta_url}"]
    if content.sign_off:
        lines += ["", markdown_to_text(content.sign_off)]
    lines += ["", "--"]
    if note:
        lines.append(note)
    lines.append(f"{t['unsubscribe']}: {unsubscribe}")
    if org.imprint_url:
        lines.append(f"{t['imprint']}: {org.imprint_url}")
    if org.privacy_url:
        lines.append(f"{t['privacy']}: {org.privacy_url}")
    lines.append(org.name)
    if org.address:
        lines.append(org.address)
    return RenderedEmail(
        subject=content.subject or "",
        preheader=content.preheader or "",
        html=html,
        text="\n".join(lines).strip() + "\n",
        language=language,
    )


def render_social(content: Content, language: str) -> SocialPost:
    return SocialPost(text=content.social_text(), language=language, media=list(content.media))
