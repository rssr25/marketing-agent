"""The text of an email: its Markdown as blocks that email_base.html.j2 draws.

What the Markdown says anyway decides the design:

* a numbered list becomes steps, each with its number in the brand's colour;
* a quote becomes a box for the one thing nobody should miss, with a short bold number at its start in large;
* a list whose points open with bold words and a colon (or a dash) becomes a table of details when what
  follows is short ("**When:** 5 October, 10:00"), and highlights with small headings when it is longer;
* a fenced block keeps its lines, for code and commands to copy;
* everything else is text, with inline styles, the only ones that mail clients reliably keep.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token

from marketing_agent.rendering.look import EmailLook

# html=False: HTML written by a model never reaches the email. breaks: a new line, as in a sign-off, is one.
_md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False, "breaks": True})
_renderer = RendererHTML()

_SEPARATOR = re.compile(r"^\s*(?::|[\u2013\u2014-]\s)\s*")  # a colon, or a dash with a space after it
_DETAIL_CHARS = 70  # longer than this, what follows a label is a text and not a detail
_FIGURE_CHARS = 14
_FENCE = re.compile(r"^(`{3,}|~{3,})[^\n]*\n(.*?)^\1[ \t]*$", re.DOTALL | re.MULTILINE)


@dataclass
class Row:
    """One point of a list, as HTML: what it is called, what it says, and its number if it is a step."""

    label: str
    text: str
    number: int = 0


@dataclass
class Block:
    kind: Literal["text", "steps", "details", "highlights", "box", "figure", "code"]
    html: str = ""
    rows: list[Row] = field(default_factory=list)


@dataclass
class _Point:
    """A point that opens with a bold label: the rest of its line, and any elements after it."""

    label: list[Token]
    rest: list[Token]
    more: list[Token]


def email_blocks(markdown: str, look: EmailLook) -> list[Block]:
    return [_block(element, look) for element in _elements(_md.parse(markdown or ""))]


def _elements(tokens: list[Token]) -> Iterator[list[Token]]:
    """What stands one after another in ``tokens``, each from its opening to its closing token."""
    depth = start = 0
    for i, token in enumerate(tokens):
        depth += token.nesting
        if depth == 0:
            yield tokens[start : i + 1]
            start = i + 1


def _block(element: list[Token], look: EmailLook) -> Block:
    kind = element[0].type
    if kind in ("fence", "code_block"):
        return Block("code", html=_code(element[0].content))
    if kind == "blockquote_open":
        return _box(element[1:-1], look)
    if kind == "ordered_list_open":
        first = int(element[0].attrGet("start") or 1)
        points = [point[1:-1] for point in _elements(element[1:-1])]
        return Block("steps", rows=[_step(point, n, look) for n, point in enumerate(points, first)])
    if kind == "bullet_list_open":
        found = [_point(point[1:-1]) for point in _elements(element[1:-1])]
        labelled = [point for point in found if point]
        if len(labelled) == len(found):
            if all(not p.more and 0 < len(_words(p.rest)) <= _DETAIL_CHARS for p in labelled):
                return Block("details", rows=[_row(p, look) for p in labelled])
            return Block("highlights", rows=[_row(_headed(p), look) for p in labelled])
    return Block("text", html=_text(element, look))


def _code(content: str) -> str:
    """Every line and indent as it is, in Outlook too, which knows neither ``pre`` nor its styles."""
    lines = []
    for line in html.escape(content.rstrip("\n")).split("\n"):
        text = line.lstrip(" ")
        lines.append("&nbsp;" * (len(line) - len(text)) + text)
    return "<br>".join(lines)


def _box(tokens: list[Token], look: EmailLook) -> Block:
    opening = _opening(tokens) if len(tokens) == 3 else None  # a single paragraph
    figure = _words(opening[0]) if opening else ""
    if opening and opening[1] and len(figure) <= _FIGURE_CHARS and any(c.isdigit() for c in figure):
        number, text = opening
        if text[0].type == "text":
            text[0].content = _SEPARATOR.sub("", text[0].content, count=1)
        return Block("figure", rows=[Row(_inline(number, look), _inline(text, look))])
    return Block("box", html=_text(tokens, look, last_margin="0"))


def _step(tokens: list[Token], number: int, look: EmailLook) -> Row:
    point = _point(tokens)
    row = _row(_headed(point), look) if point else Row("", _text(tokens, look, last_margin="0"))
    row.number = number
    return row


def _headed(point: _Point) -> _Point:
    """Its text stands on a line of its own under the label, so it starts like a sentence."""
    if point.rest and point.rest[0].type == "text" and re.match(r"[^\W\d_][^A-Z]", point.rest[0].content):
        point.rest[0].content = point.rest[0].content[0].upper() + point.rest[0].content[1:]
    return point


def _row(point: _Point, look: EmailLook) -> Row:
    more = _text(point.more, look, last_margin="0") if point.more else ""
    return Row(_inline(point.label, look), _inline(point.rest, look) + more)


def _opening(tokens: list[Token]) -> tuple[list[Token], list[Token]] | None:
    """The bold words that the first line of ``tokens`` opens with, and the rest of that line."""
    inline = tokens[1] if len(tokens) > 1 and tokens[1].type == "inline" else None
    children = [t for t in (inline.children or []) if t.type != "text" or t.content] if inline else []
    if not children or children[0].type != "strong_open":
        return None
    end = next(i for i, token in enumerate(children) if token.type == "strong_close")
    return children[1:end], children[end + 1 :]


def _point(tokens: list[Token]) -> _Point | None:
    """A point as label and text; None when its bold words are only the start of a sentence."""
    opening = _opening(tokens)
    if opening is None:
        return None
    label, rest = opening
    more = tokens[len(next(_elements(tokens))) :]
    if not label or not (rest or more):
        return None
    ended = label[-1].type == "text" and label[-1].content.rstrip().endswith((":", ".", "!", "?"))
    separated = bool(rest) and rest[0].type == "text" and _SEPARATOR.match(rest[0].content)
    if not ended and not separated:
        return None
    if ended:
        label[-1].content = label[-1].content.rstrip().rstrip(":.")
    if rest and rest[0].type == "text":
        rest[0].content = _SEPARATOR.sub("", rest[0].content, count=1).lstrip()
    return _Point(label, rest, more)


def _words(tokens: list[Token]) -> str:
    return "".join(token.content for token in tokens if token.type in ("text", "code_inline")).strip()


def _inline(tokens: list[Token], look: EmailLook) -> str:
    for token in tokens:
        if token.type == "link_open":
            token.attrSet("style", _link(look))
    return _renderer.renderInline(tokens, _md.options, {}).strip()


def _link(look: EmailLook) -> str:
    return f"color: {look.link_color}; text-decoration: underline;"


def _text(tokens: list[Token], look: EmailLook, *, last_margin: str = "16px") -> str:
    """Ordinary Markdown, with the style of each element on the element."""
    text = f"font-size: 16px; line-height: 26px; color: {look.text_color};"

    def heading(margin: str, size: int, line: int) -> str:
        size_and_colour = f"font-size: {size}px; line-height: {line}px; color: {look.heading_color};"
        return f"margin: {margin}; font-weight: 700; {size_and_colour}"

    styles = {
        "p": f"margin: 0 0 16px; {text}",
        "h1": heading("24px 0 12px", 22, 30),
        "h2": heading("24px 0 12px", 20, 28),
        "h3": heading("20px 0 8px", 17, 24),
        "ul": "margin: 0 0 16px; padding: 0 0 0 24px;",
        "ol": "margin: 0 0 16px; padding: 0 0 0 24px;",
        "li": f"margin: 0 0 8px; {text}",
        "a": _link(look),
        "blockquote": f"margin: 0 0 16px; padding: 2px 0 2px 16px; border-left: 3px solid {look.color};",
        "hr": "border: 0; border-top: 1px solid #e5e7eb; margin: 24px 0;",
        "img": "display: block; width: 100%; max-width: 100%; height: auto; border: 0; border-radius: 8px;",
        "code": "font-family: Menlo, Consolas, monospace; font-size: 14px;",
    }

    def style(items: list[Token]) -> None:
        for token in items:
            if token.tag in styles and token.nesting >= 0:
                token.attrSet("style", styles[token.tag])
            if token.children:
                style(token.children)

    style(tokens)
    paragraphs = [token for token in tokens if token.type == "paragraph_open"]
    if paragraphs:
        paragraphs[-1].attrSet("style", f"margin: 0 0 {last_margin}; {text}")
    return _renderer.render(tokens, _md.options, {})


def markdown_to_text(markdown: str) -> str:
    """Readable plain-text alternative: keep link targets and code, drop Markdown punctuation."""
    parts = _FENCE.split(markdown or "")  # text, fence, code, text, fence, code, ..., text
    text = "".join(part if n % 3 == 2 else _without_marks(part) for n, part in enumerate(parts) if n % 3 != 1)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _without_marks(text: str) -> str:
    text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", r"\1 (\2)", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^>[ \t]?", "", text, flags=re.MULTILINE)  # a box there, a quoted reply in plain text
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return re.sub(r"[ \t]+$", "", text, flags=re.MULTILINE)  # Markdown line breaks end in two spaces
