"""What the system knows about languages (languages.yaml): their names, how they write months and weekdays,
the words at the foot of an email, and where the law wants an imprint in it."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

LANGUAGES: dict[str, dict[str, Any]] = yaml.safe_load(
    Path(__file__).with_suffix(".yaml").read_text(encoding="utf-8")
)
LANGUAGES["no"] = LANGUAGES["nb"]  # both stand for Norwegian
FOOTER_KEYS = tuple(LANGUAGES["en"]["footer"])

# Where a commercial email has to lead to an imprint: Germany, Austria, Switzerland and Liechtenstein.
_IMPRINT_ZONES = {"Europe/Berlin", "Europe/Busingen", "Europe/Vienna", "Europe/Zurich", "Europe/Vaduz"}


def base(language: str) -> str:
    """The language of a regional variant: "pt" for "pt-BR"."""
    return language.lower().replace("_", "-").split("-")[0]


def language_name(code: str) -> str:
    """What people call it: Portuguese for "pt", Portuguese (BR) for "pt-BR", and the code itself when it is
    not listed."""
    known = LANGUAGES.get(base(code))
    if known is None:
        return code
    region = code.replace("_", "-").partition("-")[2]
    return known["name"] + (f" ({region})" if region else "")


def language_code(name: str) -> str:
    """The code of a language by its English name, "fr" for "French"; empty when it is not listed."""
    plain = name.partition("(")[0].strip().lower()
    return next((code for code, known in LANGUAGES.items() if known["name"].lower() == plain), "")


def right_to_left(language: str) -> bool:
    return bool(LANGUAGES.get(base(language), {}).get("rtl"))


def month_numbers() -> dict[str, int]:
    """Every month name of every language, with its number."""
    return {name: i for known in LANGUAGES.values() for i, name in enumerate(known.get("months", []), 1)}


def weekday_numbers() -> dict[str, int]:
    """Every weekday's name in every language, with its number; Monday is 0, as in ``date.weekday``."""
    numbers: dict[str, int] = {}
    for known in LANGUAGES.values():
        for i, forms in enumerate(known.get("weekdays", [])):
            numbers |= dict.fromkeys([forms] if isinstance(forms, str) else forms, i)
    return numbers


def missing_words(language: str, own: Mapping[str, str]) -> list[str]:
    """What a project's words for ``language`` leave open when the language has no footer built in."""
    built_in = LANGUAGES.get(base(language), {}).get("footer")
    return [] if built_in else [key for key in FOOTER_KEYS if key not in own]


def footer_words(language: str, own: Mapping[str, Mapping[str, str]]) -> dict[str, str] | None:
    """The footer's words in ``language``, a project's ``own`` before the built-in ones; None when nobody
    has given any."""
    words = dict(LANGUAGES.get(base(language), {}).get("footer", {}))
    for key in dict.fromkeys((base(language), language)):
        words.update(own.get(key, {}))
    return words or None


def imprint_needed(timezone: str, language: str) -> bool:
    """Whether an email in ``language`` from a team in ``timezone`` has to lead to an imprint."""
    return timezone in _IMPRINT_ZONES or base(language) == "de"
