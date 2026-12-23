"""The brand as colours and a font that stay readable, whatever the brand is."""

from __future__ import annotations

from dataclasses import dataclass

from marketing_agent.config import BrandConfig

_SYSTEM_FONTS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
_WHITE = "#ffffff"
_INK = "#111827"
_TINT = 0.09  # how much of the main colour a highlighted box holds


def _channels(colour: str) -> tuple[int, int, int]:
    r, g, b = (int(colour[i : i + 2], 16) for i in (1, 3, 5))
    return r, g, b


def _luminance(colour: str) -> float:
    def channel(value: int) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = map(channel, _channels(colour))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    """WCAG contrast ratio of two #rrggbb colours, from 1 to 21."""
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _tint(colour: str) -> str:
    return "#" + "".join(f"{round(c * _TINT + 255 * (1 - _TINT)):02x}" for c in _channels(colour))


@dataclass(frozen=True)
class EmailLook:
    """Text on the button, links and the footer meet WCAG AA contrast, also around a dark background. A
    brand colour that would vanish on the white card gives way to the text's colour."""

    name: str
    logo_url: str | None
    logo_width: int
    color: str
    button_text: str
    link_color: str
    color_on_background: str
    tint: str
    text_color: str
    heading_color: str
    muted: str
    background: str
    font_stack: str

    @classmethod
    def of(cls, brand: BrandConfig, fallback_name: str) -> EmailLook:
        text, background = brand.text_color, brand.background
        color = brand.color if contrast(brand.color, _WHITE) >= 1.25 else text
        # The page around the white card may be dark, and then the text's own colour would vanish on it.
        muted = next((c for c in ("#4b5563", "#d1d5db") if contrast(c, background) >= 4.5), None)
        on_background = max((text, _WHITE, _INK), key=lambda c: contrast(c, background))
        return cls(
            name=brand.name or fallback_name,
            logo_url=brand.logo_url,
            logo_width=brand.logo_width,
            color=color,
            button_text=_WHITE if contrast(color, _WHITE) >= contrast(color, _INK) else _INK,
            link_color=color if contrast(color, _WHITE) >= 4.5 else text,
            color_on_background=color if contrast(color, background) >= 3 else on_background,
            tint=_tint(color),
            text_color=text,
            heading_color=text,
            muted=muted or on_background,
            background=background,
            font_stack=f"'{brand.font}', {_SYSTEM_FONTS}" if brand.font else _SYSTEM_FONTS,
        )
