"""Turn approved content into what a provider sends: HTML + plain-text email, or a social post."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markdown_it import MarkdownIt

from marketing_agent.knowledge import KnowledgeBase
from marketing_agent.models import Content, MediaRef

_env = Environment(
    loader=FileSystemLoader(str(Path(__file__).parent)),
    autoescape=select_autoescape(["html", "j2"]),
    keep_trailing_newline=True,
)
# html=False: raw HTML written by a model never reaches the email or a page.
_md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False})
_md_page = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable("table")

FOOTER_TEXT = {
    "en": {
        "unsubscribe": "Unsubscribe",
        "imprint": "Imprint",
        "privacy": "Privacy",
        "why": "Why you get this email",
    },
    "de": {
        "unsubscribe": "Abmelden",
        "imprint": "Impressum",
        "privacy": "Datenschutz",
        "why": "Warum Sie diese E-Mail erhalten",
    },
    "pt": {
        "unsubscribe": "Cancelar subscrição",
        "imprint": "Ficha técnica",
        "privacy": "Privacidade",
        "why": "Porque recebe este e-mail",
    },
    "fr": {
        "unsubscribe": "Se désabonner",
        "imprint": "Mentions légales",
        "privacy": "Confidentialité",
        "why": "Pourquoi vous recevez cet e-mail",
    },
    "es": {
        "unsubscribe": "Darse de baja",
        "imprint": "Aviso legal",
        "privacy": "Privacidad",
        "why": "Por qué recibes este correo",
    },
}


def footer_text(language: str) -> dict[str, str]:
    return FOOTER_TEXT.get(language, FOOTER_TEXT["en"])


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


def markdown_to_html(markdown: str) -> str:
    return _md.render(markdown or "")


def page_markdown_to_html(markdown: str) -> str:
    """Markdown for dashboard pages (reports, the onboarding plan), where tables are allowed."""
    return _md_page.render(markdown or "")


def markdown_to_text(markdown: str) -> str:
    """Readable plain-text alternative: keep link targets, drop Markdown punctuation."""
    text = markdown or ""
    text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", r"\1 (\2)", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def render_email(
    content: Content,
    kb: KnowledgeBase,
    *,
    language: str,
    unsubscribe: str,
    audience_note: str = "",
) -> RenderedEmail:
    """Render with a mandatory footer (unsubscribe, imprint, privacy, sender address).

    ``unsubscribe`` is the provider's merge tag (e.g. ``[[UNSUB_LINK_EN]]``, ``*|UNSUB|*``) or a real URL.
    """
    org = kb.facts.organization
    t = footer_text(language)
    note = f"{t['why']}: {audience_note}" if audience_note else ""
    html = _env.get_template("email_base.html.j2").render(
        language=language,
        subject=content.subject or "",
        preheader=content.preheader or "",
        body_html=markdown_to_html(content.body),
        unsubscribe=unsubscribe,
        imprint_url=org.imprint_url,
        privacy_url=org.privacy_url,
        org_name=org.name,
        address_lines=(org.address or "").splitlines(),
        audience_note=note,
        t=t,
    )
    lines = [markdown_to_text(content.body), "", "--"]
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
