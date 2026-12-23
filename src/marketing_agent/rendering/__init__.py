"""Turn approved content into what a provider sends: HTML + plain-text email, or a social post."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markdown_it import MarkdownIt
from markdown_it.token import Token

from marketing_agent.config import BrandConfig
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
        "stop": "No more emails?",
        "stop_text": "{name} stops sending you emails from this list.",
        "stopped": "You are unsubscribed",
        "stopped_text": "{name} sends you no more emails from this list.",
    },
    "de": {
        "unsubscribe": "Abmelden",
        "imprint": "Impressum",
        "privacy": "Datenschutz",
        "why": "Warum Sie diese E-Mail erhalten",
        "stop": "Keine E-Mails mehr?",
        "stop_text": "{name} schickt Ihnen dann keine E-Mails aus diesem Verteiler mehr.",
        "stopped": "Sie sind abgemeldet",
        "stopped_text": "{name} schickt Ihnen keine E-Mails aus diesem Verteiler mehr.",
    },
    "pt": {
        "unsubscribe": "Cancelar subscrição",
        "imprint": "Ficha técnica",
        "privacy": "Privacidade",
        "why": "Porque recebe este e-mail",
        "stop": "Não quer mais e-mails?",
        "stop_text": "{name} deixa de lhe enviar e-mails desta lista.",
        "stopped": "Subscrição cancelada",
        "stopped_text": "{name} já não lhe envia e-mails desta lista.",
    },
    "fr": {
        "unsubscribe": "Se désabonner",
        "imprint": "Mentions légales",
        "privacy": "Confidentialité",
        "why": "Pourquoi vous recevez cet e-mail",
        "stop": "Plus d'e-mails ?",
        "stop_text": "{name} ne vous enverra plus d'e-mails de cette liste.",
        "stopped": "Désabonnement confirmé",
        "stopped_text": "{name} ne vous enverra plus d'e-mails de cette liste.",
    },
    "es": {
        "unsubscribe": "Darse de baja",
        "imprint": "Aviso legal",
        "privacy": "Privacidad",
        "why": "Por qué recibes este correo",
        "stop": "¿No quieres más correos?",
        "stop_text": "{name} dejará de enviarte correos de esta lista.",
        "stopped": "Baja confirmada",
        "stopped_text": "{name} ya no te enviará correos de esta lista.",
    },
}


def footer_text(language: str) -> dict[str, str]:
    """The words around an email that no model writes: its footer, and the page behind 'unsubscribe'."""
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
    text = re.sub(r"[ \t]+$", "", text, flags=re.MULTILINE)  # Markdown line breaks end in two spaces
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_SYSTEM_FONTS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
_RTL = {"ar", "fa", "he", "ur", "yi"}
# Keeps mail clients from showing the start of the body after the preheader in the inbox list.
_PREHEADER_SPACER = "&#847;&zwnj;&nbsp;" * 60
_WHITE = "#ffffff"
_INK = "#111827"


def _luminance(colour: str) -> float:
    def channel(hex_pair: str) -> float:
        c = int(hex_pair, 16) / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(colour[i : i + 2]) for i in (1, 3, 5))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    """WCAG contrast ratio of two #rrggbb colours, from 1 to 21."""
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


@dataclass(frozen=True)
class EmailLook:
    """The brand turned into colours that stay readable: text on the button, links and the footer meet
    WCAG AA contrast whatever the brand colour is."""

    name: str
    logo_url: str | None
    logo_width: int
    color: str
    button_text: str
    link_color: str
    color_on_background: str
    text_color: str
    heading_color: str
    muted: str
    background: str
    font_stack: str

    @classmethod
    def of(cls, brand: BrandConfig, fallback_name: str) -> EmailLook:
        color, text, background = brand.color, brand.text_color, brand.background
        muted = "#4b5563" if contrast("#4b5563", background) >= 4.5 else text
        return cls(
            name=brand.name or fallback_name,
            logo_url=brand.logo_url,
            logo_width=brand.logo_width,
            color=color,
            button_text=_WHITE if contrast(color, _WHITE) >= contrast(color, _INK) else _INK,
            link_color=color if contrast(color, _WHITE) >= 4.5 else text,
            color_on_background=color if contrast(color, background) >= 3 else text,
            text_color=text,
            heading_color=text,
            muted=muted,
            background=background,
            font_stack=f"'{brand.font}', {_SYSTEM_FONTS}" if brand.font else _SYSTEM_FONTS,
        )


def email_body_html(markdown: str, look: EmailLook) -> str:
    """The Markdown body with inline styles, which is what mail clients reliably keep."""
    p = f"margin: 0 0 16px; font-size: 16px; line-height: 26px; color: {look.text_color};"

    def heading(margin: str, size: int, line: int) -> str:
        size_and_colour = f"font-size: {size}px; line-height: {line}px; color: {look.heading_color};"
        return f"margin: {margin}; font-weight: 700; {size_and_colour}"

    styles = {
        "p": p,
        "h1": heading("24px 0 12px", 22, 30),
        "h2": heading("24px 0 12px", 20, 28),
        "h3": heading("20px 0 8px", 17, 24),
        "ul": "margin: 0 0 16px; padding: 0 0 0 24px;",
        "ol": "margin: 0 0 16px; padding: 0 0 0 24px;",
        "li": f"margin: 0 0 8px; font-size: 16px; line-height: 26px; color: {look.text_color};",
        "a": f"color: {look.link_color}; text-decoration: underline;",
        "blockquote": f"margin: 0 0 16px; padding: 2px 0 2px 16px; border-left: 3px solid {look.color};",
        "hr": "border: 0; border-top: 1px solid #e5e7eb; margin: 24px 0;",
        "img": "display: block; max-width: 100%; height: auto; border: 0;",
        "code": "font-family: Menlo, Consolas, monospace; font-size: 14px;",
    }
    tokens = _md.parse(markdown or "")

    def walk(items: list[Token]) -> None:
        for token in items:
            if token.tag in styles and token.nesting >= 0:
                token.attrSet("style", styles[token.tag])
            if token.children:
                walk(token.children)

    walk(tokens)
    return _md.renderer.render(tokens, _md.options, {})


def render_email(
    content: Content,
    kb: KnowledgeBase,
    *,
    language: str,
    unsubscribe: str,
    audience_note: str = "",
    brand: BrandConfig | None = None,
) -> RenderedEmail:
    """Render with a mandatory footer (unsubscribe, imprint, privacy, sender address).

    ``unsubscribe`` is the provider's merge tag (e.g. ``[[UNSUB_LINK_EN]]``, ``*|UNSUB|*``), a variable the
    product fills in (``{{ unsubscribe_url }}``) or a real URL. ``content.footer_note`` says why the person
    gets the email; without it the audience's description does.
    """
    org = kb.facts.organization
    t = footer_text(language)
    look = EmailLook.of(brand or BrandConfig(), kb.facts.product.name)
    note = content.footer_note or (f"{t['why']}: {audience_note}" if audience_note else "")
    cta_label = (content.cta_label or "").strip() if content.cta_url else ""
    html = _env.get_template("email_base.html.j2").render(
        language=language,
        direction="rtl" if language.split("-")[0] in _RTL else "ltr",
        subject=content.subject or "",
        preheader=content.preheader or "",
        spacer=_PREHEADER_SPACER,
        headline=content.headline or "",
        body_html=email_body_html(content.body, look),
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
