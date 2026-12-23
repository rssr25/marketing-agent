"""How the product looks: what its website shows of the brand, and an email that shows a look as it is chosen.

Reading the look needs no model. It is a guess from the page's markup and stylesheets, which the person sees
applied to a real email and confirms or changes.
"""

from __future__ import annotations

import colorsys
import math
import re
from collections import defaultdict
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

from marketing_agent.config import BrandConfig
from marketing_agent.knowledge import Facts, KnowledgeBase, Organization, Program
from marketing_agent.models import Content
from marketing_agent.onboarding.models import BrandKit, FoundLook, ProductProfile
from marketing_agent.rendering import RenderedEmail, render_email

MAX_STYLESHEETS = 6
_GOOGLE_FONTS = "fonts.googleapis.com"
MAX_COLORS = 4
# Mail programs show these; SVG not at all, WebP not in every Outlook.
MAIL_IMAGES = {".png", ".jpg", ".jpeg", ".gif"}
_BRAND_WORD = re.compile(
    r"(?:^|-)(?:primary|brand|accent|main|theme|corporate)(?:-(?:color|colour|default|500|600))?$"
)
_BUTTON = re.compile(r"btn|button|cta", re.IGNORECASE)
_STATUS = re.compile(r"danger|success|warning|info|error|alert|disabled|cookie|consent", re.IGNORECASE)
_LINK = re.compile(r"(?:^|,)\s*a(?::link)?\s*(?:,|$)")
_WHOLE_PAGE = re.compile(r"(?:^|[,\s])(?:body|html|:root|\*)(?:$|[,\s])")
_COLOURED = {"background", "background-color", "color", "border-color", "fill"}
_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_VAR = re.compile(r"var\(\s*(--[\w-]+)\s*(?:,\s*([^()]*(?:\([^()]*\))?[^()]*))?\)")
_HEX = re.compile(r"#([0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b")
_FUNCTION = re.compile(r"\b(rgba?|hsla?|oklch)\(([^()]*)\)", re.IGNORECASE)
_TRIPLE = re.compile(r"^[\d.]+(?:deg)?[\s,]+[\d.]+%?[\s,]+[\d.]+%?$")
_LIBRARY = re.compile(r"^--(?:swiper|wp-admin|splide|plyr|toastify|fancybox|f-|fc-|glide|tw-)")
_GENERIC_FONTS = {
    "inherit", "initial", "unset", "revert", "serif", "sans-serif", "monospace", "cursive", "fantasy",
    "system-ui", "ui-sans-serif", "ui-serif", "ui-monospace", "-apple-system", "blinkmacsystemfont",
    "segoe ui", "helvetica", "helvetica neue", "arial", "times", "times new roman", "georgia", "verdana",
    "tahoma", "courier", "courier new", "menlo", "consolas", "monaco",
}  # fmt: skip
_NO_TEXT_FONT = re.compile(r"icon|awesome|material|glyph|symbol|emoji|mono|code", re.IGNORECASE)
_FONT_STYLE = re.compile(r"[\s_-]*(?:variable|var|bold|semibold|medium|regular|book|light)$", re.IGNORECASE)

Fetch = Callable[[str], str | None]


# --------------------------------------------------------------------------- colours


def _to_hex(red: float, green: float, blue: float) -> str:
    return "#" + "".join(f"{max(0, min(255, round(c * 255))):02x}" for c in (red, green, blue))


def _oklch(lightness: float, chroma: float, hue: float) -> str:
    """OKLCH to sRGB (Björn Ottosson's matrices), clipped to what a screen shows."""
    a, b = chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))
    l_ = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m_ = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s_ = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    linear = (
        4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
        -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
        -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_,
    )
    red, green, blue = (12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055 for c in linear)
    return _to_hex(red, green, blue)


def _numbers(text: str) -> list[tuple[float, bool]]:
    """The numbers of a colour function, each with whether it is a percentage."""
    return [(float(n), bool(p)) for n, p in re.findall(r"(-?\d*\.?\d+)(%?)", text)]


def _colour(value: str) -> str | None:
    """The first opaque colour in a CSS value as #rrggbb, or None."""
    if match := _HEX.search(value):
        digits = match[1].lower()
        if len(digits) == 3:
            return "#" + "".join(c * 2 for c in digits)
        return f"#{digits[:6]}" if len(digits) == 6 or digits[6:] == "ff" else None
    name, inner = "", value.strip()
    if match := _FUNCTION.search(value):
        name, inner = match[1].lower(), match[2]
    elif not _TRIPLE.match(inner):  # design systems store "221 83% 53%" and wrap it in hsl() where it is used
        return None
    parts = _numbers(inner)
    if len(parts) < 3 or (len(parts) > 3 and parts[3][0] / (100 if parts[3][1] else 1) < 0.95):
        return None
    (x, _), (y, y_percent), (z, _) = parts[:3]
    if name == "oklch":
        return _oklch(x / 100 if parts[0][1] else x, y / 250 if y_percent else y, z)
    if name.startswith("hsl") or (not name and y_percent):
        return _to_hex(*colorsys.hls_to_rgb((x % 360) / 360, z / 100, y / 100))
    return _to_hex(x / 255, y / 255, z / 255) if max(x, y, z) <= 255 else None


def _is_vivid(colour: str) -> bool:
    """Neither a grey, near black or near white, nor a tint too pale to carry a button."""
    channels = [int(colour[i : i + 2], 16) for i in (1, 3, 5)]
    return max(channels) - min(channels) > 40 and (max(channels) + min(channels)) / 510 <= 0.85


def _apart(a: str, b: str) -> bool:
    return sum(abs(int(a[i : i + 2], 16) - int(b[i : i + 2], 16)) for i in (1, 3, 5)) > 90


# --------------------------------------------------------------------------- reading a page and its styles


class _Markup(HTMLParser):
    """The parts of a page that say how it looks."""

    def __init__(self, site: str) -> None:
        super().__init__(convert_charrefs=True)
        self.site = site  # the name in the address: tells the page's own logo from those of its customers
        self.theme: list[str] = []
        self.stylesheets: list[str] = []
        self.icon = (0, "")  # size, address
        self.logos: list[str] = []
        self.other_logos: list[str] = []
        self.css: list[str] = []
        self._style = False
        self._header = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k: v or "" for k, v in attrs}
        rel = values.get("rel", "").lower().split()
        if tag == "style":
            self._style = True
        elif tag in ("header", "nav"):
            self._header += 1
        elif tag == "meta" and values.get("name", "").lower() == "theme-color":
            if "dark" not in values.get("media", ""):
                self.theme.append(values.get("content", ""))
        elif tag == "link" and values.get("href"):
            if "stylesheet" in rel:
                self.stylesheets.append(values["href"])
            elif "apple-touch-icon" in rel or "apple-touch-icon-precomposed" in rel:
                size = int((re.match(r"\d+", values.get("sizes", "")) or ["180"])[0])
                self.icon = max(self.icon, (size, values["href"]))
        elif tag == "img":
            source = values.get("src") or values.get("data-src", "")
            about = [urlsplit(source).path, *(values.get(k, "") for k in ("alt", "class", "id"))]
            named = " ".join(about).lower()
            if "logo" in named and source and not source.startswith("data:"):
                if self._header:
                    self.logos.append(source)
                elif self.site and self.site in named:
                    self.other_logos.append(source)
        if values.get("style") and (tag == "button" or _BUTTON.search(values.get("class", ""))):
            self.css.append(f"button{{{values['style']}}}")

    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self._style = False
        elif tag in ("header", "nav"):
            self._header = max(0, self._header - 1)

    def handle_data(self, data: str) -> None:
        if self._style:
            self.css.append(data)


def _resolve(value: str, variables: dict[str, str]) -> str:
    for _ in range(4):
        resolved = _VAR.sub(lambda m: variables.get(m[1], m[2] or ""), value)
        if resolved == value:
            break
        value = resolved
    return value


def _family(value: str) -> str | None:
    """The font a stack asks for first, unless that is one every computer has anyway."""
    name = value.split("!")[0].split(",")[0].strip().strip("\"'").strip()
    if not name or name.lower() in _GENERIC_FONTS or _NO_TEXT_FONT.search(name):
        return None
    return _FONT_STYLE.sub("", name) or name


def _read_css(css: str) -> tuple[dict[str, float], dict[str, float]]:
    """Colours and font families, each with how strongly the styles speak for it."""
    declared: list[tuple[str, str, str]] = []
    variables: dict[str, str] = {}
    for rule in _RULE.finditer(_COMMENT.sub("", css)):
        selector = rule[1].strip()
        for declaration in rule[2].split(";"):
            name, _, value = declaration.partition(":")
            name, value = name.strip().lower(), value.strip()
            if value and not name.startswith("--"):
                declared.append((selector, name, value))
            elif value and "dark" not in selector and not _LIBRARY.match(name):
                variables[name] = value
    colours: dict[str, float] = defaultdict(float)
    fonts: dict[str, float] = defaultdict(float)

    def count(value: str, weight: float) -> None:
        if colour := _colour(_resolve(value, variables)):
            colours[colour] += weight

    for name, value in variables.items():
        if _BRAND_WORD.search(name.removeprefix("--")):
            count(value, 6)
    for selector, name, value in declared:
        if name == "font-family":
            if family := _family(_resolve(value, variables)):
                fonts[family] += 5 if _WHOLE_PAGE.search(selector) else 0.2
        elif name in _COLOURED and not _STATUS.search(selector):
            on_button = name.startswith("background") and _BUTTON.search(selector)
            on_link = name == "color" and _LINK.search(selector)
            count(value, 3 if on_button else 2 if on_link else 0.2)
    return colours, fonts


def _web_fonts(addresses: list[str]) -> list[str]:
    """Families that a Google Fonts address names."""
    found = []
    for address in addresses:
        if urlsplit(address).hostname == _GOOGLE_FONTS:
            for family in parse_qs(urlsplit(address).query).get("family", []):
                found += [_family(part.split(":")[0]) for part in family.split("|")]
    return [f for f in found if f]


def _strongest(weights: dict[str, float]) -> list[str]:
    return sorted(weights, key=lambda key: -weights[key])


def find_look(markup: str, url: str, fetch: Fetch) -> FoundLook:
    """What a page shows of the brand. ``fetch`` returns the text of a stylesheet, or None."""
    page = _Markup((urlsplit(url).hostname or "").removeprefix("www.").split(".")[0].lower())
    page.feed(markup)
    page.close()
    sheets = [urljoin(url, href) for href in page.stylesheets]
    own_sheets = [s for s in sheets if urlsplit(s).hostname != _GOOGLE_FONTS][:MAX_STYLESHEETS]
    colours, fonts = _read_css("\n".join([*(fetch(s) or "" for s in own_sheets), *page.css]))
    for value in page.theme:
        if colour := _colour(value):
            colours[colour] += 4
    for family in _web_fonts(sheets):
        fonts[family] += 1

    chosen: list[str] = []
    for colour in _strongest(colours):
        if colours[colour] >= 1 and _is_vivid(colour) and all(_apart(colour, other) for other in chosen):
            chosen.append(colour)
    families = {name.lower(): name for name in reversed(_strongest(fonts))}
    found = FoundLook(colors=chosen[:MAX_COLORS], fonts=[*reversed(families.values())][:2])

    logos = [urljoin(url, source) for source in [*page.logos, *page.other_logos]]
    usable = [a for a in logos if a.startswith("https://") and _suffix(a) in MAIL_IMAGES][:3]
    icon = urljoin(url, page.icon[1]) if page.icon[1] else ""
    found.logos = list(dict.fromkeys([*usable, *([icon] if _suffix(icon) in MAIL_IMAGES else [])]))
    if logos and _suffix(logos[0]) == ".svg":
        found.notes.append(
            "The logo on your website is an SVG, which mail programs do not show. Put a PNG of it on the "
            "website and give its address here."
        )
    return found


def _suffix(address: str) -> str:
    return PurePosixPath(urlsplit(address).path).suffix.lower()


# --------------------------------------------------------------------------- the chosen look


def brand_settings(kit: BrandKit, name: str) -> dict[str, Any]:
    """The ``brand`` part of config.yaml: the first colour is the main one, the first font the font. Without a
    kit, a neutral design with the product's name at the top."""
    settings: dict[str, Any] = {"name": name}
    if kit.logo_url:
        settings["logo_url"] = kit.logo_url
    if kit.colors:
        settings["color"] = kit.colors[0]
    if font := next((f for f in kit.fonts if re.fullmatch(r"[\w .\-]+", f)), None):
        settings["font"] = font
    return settings


def sample_email(profile: ProductProfile, kit: BrandKit) -> RenderedEmail:
    """The product's own words in the chosen look, so that the look is judged on a real email."""
    org, name = profile.organization, profile.name or "Your product"
    home = org.website or profile.links.get("home") or next(iter(profile.links.values()), "")
    facts = Facts(
        organization=Organization(
            name=org.name or name,
            imprint_url=org.imprint_url or None,
            privacy_url=org.privacy_url or None,
            address=org.address or None,
        ),
        program=Program(name=name),
    )
    said = re.split(r"(?<=[.!?])\s+", " ".join(profile.description.split()))
    body = " ".join(said[:3])
    if profile.claims:
        body += "\n\n" + "\n".join(f"- {claim}" for claim in profile.claims[:3])
    content = Content(
        subject=profile.one_liner or name,
        preheader=" ".join(said[:1]),
        headline=profile.one_liner or name,
        body=body.strip() or name,
        cta_label=(urlsplit(home).hostname or "").removeprefix("www.") or name,
        cta_url=home or "https://example.org/",
    )
    return render_email(
        content,
        KnowledgeBase(root=Path(), facts=facts),
        language=(profile.languages or ["en"])[0],
        unsubscribe="#",
        brand=BrandConfig(**brand_settings(kit, name)),
    )
