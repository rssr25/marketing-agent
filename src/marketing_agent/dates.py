"""Dates in texts, and texts about dates: which days a draft names, whether the weekday beside one is right,
how far away a day is, and when the days come that move from year to year. Models are bad at all of it."""

from __future__ import annotations

import re
from datetime import date, timedelta

from marketing_agent.languages import month_numbers, weekday_numbers

MONTHS = month_numbers() | {"jän": 1, "jänner": 1, "maerz": 3, "marco": 3, "sept": 9}
for _abbreviations in (
    "jan feb mar apr may jun jul aug sep oct nov dec",
    "jan feb mär apr mai jun jul aug sep okt nov dez",
):
    for _i, _name in enumerate(_abbreviations.split(), 1):
        MONTHS.setdefault(_name, _i)
WEEKDAYS = weekday_numbers()


def _any_of(names: dict[str, int]) -> str:
    return "|".join(sorted((re.escape(name) for name in names), key=len, reverse=True))


_ISO = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_DOTTED = re.compile(r"(?<![\d.])(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})?(?![\d])")
# 24/12/2027 in most of the world, 12/24/2027 in the USA. Without the year it could be 24/7.
_SLASHED = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{4})(?![\d/])")
_DAY_MONTH = re.compile(
    rf"(?<!\d)(\d{{1,2}})(?:\.|er|º)?\s*(?:de\s+)?({_any_of(MONTHS)})\b\.?(?:\s+(?:de\s+)?(\d{{4}}))?",
    re.IGNORECASE,
)
_MONTH_DAY = re.compile(
    rf"\b({_any_of(MONTHS)})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(\d{{4}}))?", re.IGNORECASE
)
# "Saturday, 2 January", "Samstag, den 2. Januar", "sábado 2 de enero", "Saturday the 2nd of January"
_WEEKDAY_BEFORE = re.compile(
    rf"\b({_any_of(WEEKDAYS)})[ ,(\u00a0]+(?:(?:the|den|der|dem|le|el|il|dia|día|dne) )?$", re.IGNORECASE
)
_WEEKDAY_AFTER = re.compile(rf"^\s*\(({_any_of(WEEKDAYS)})\)", re.IGNORECASE)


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


def _dates(text: str, ref: date) -> list[tuple[re.Match[str], list[date]]]:
    """Every date in ``text`` with what it can mean."""
    found: list[tuple[re.Match[str], list[date]]] = []
    taken: list[tuple[int, int]] = []

    def add(match: re.Match[str], *readings: date | None) -> None:
        values = list(dict.fromkeys(value for value in readings if value is not None))
        if not values or any(s <= match.start() < e for s, e in taken):
            return
        taken.append((match.start(), match.end()))
        found.append((match, values))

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


def extract_dates(text: str, ref: date) -> list[tuple[str, date]]:
    """Find dates written as 2027-12-01, 01.12.2027, 1.12., 1. Dezember, December 1st, 1 de dezembro, ...
    A date that can be read in two ways, as 5/6/2027, is there twice. ``ref`` is the day the text is read: a
    date without a year is the one closest to it."""
    return [(match.group(0).strip(), value) for match, values in _dates(text, ref) for value in values]


def wrong_weekdays(text: str, ref: date) -> list[tuple[str, date]]:
    """Dates that stand beside the wrong weekday, as "Saturday, 3 January 2027", with the day they are."""
    wrong = []
    for match, values in _dates(text, ref):
        beside = _WEEKDAY_BEFORE.search(text[max(0, match.start() - 30) : match.start()])
        after = None if beside else _WEEKDAY_AFTER.search(text[match.end() :])
        named = beside or after
        if named and WEEKDAYS[named.group(1).lower()] not in [value.weekday() for value in values]:
            phrase = f"{beside.group(0)}{match.group(0)}" if beside else f"{match.group(0)}{named.group(0)}"
            wrong.append((" ".join(phrase.split()), values[0]))
    return wrong


def day_name(value: date) -> str:
    """Saturday 30 January 2027"""
    return f"{value:%A} {value.day} {value:%B %Y}"


def distance(value: date, since: date) -> str:
    """How far away ``value`` is on the day ``since``: in 33 days, tomorrow, 2 days ago."""
    days = (value - since).days
    if abs(days) <= 1:
        return {0: "today", 1: "tomorrow", -1: "yesterday"}[days]
    return f"in {days} days" if days > 0 else f"{-days} days ago"


def easter(year: int) -> date:
    """Easter Sunday of the Western churches (Gauss, in the form of Meeus, Jones and Butcher)."""
    a, b, c = year % 19, year // 100, year % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    e = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * e) // 451
    month, day = divmod(h + e - 7 * m + 114, 31)
    return date(year, month, day + 1)


def first_weekday(year: int, month: int, weekday: int, *, week: int = 1) -> date:
    """The first Monday (0), Tuesday (1), ... of a month, or that of a later ``week``."""
    start = date(year, month, 1)
    return start + timedelta(days=(weekday - start.weekday()) % 7 + 7 * (week - 1))


def moving_days(year: int) -> dict[str, date]:
    """Well-known days that fall on another date each year and that a plan may rest on."""
    sunday = easter(year)
    french = first_weekday(year, 6, 6) - timedelta(days=7)  # the last Sunday in May
    if french == sunday + timedelta(days=49):  # Pentecost
        french += timedelta(days=7)
    thanksgiving = first_weekday(year, 11, 3, week=4)
    return {
        "Mother's Day in the United Kingdom and Ireland": sunday - timedelta(days=21),
        "Good Friday": sunday - timedelta(days=2),
        "Easter Sunday": sunday,
        "Mother's Day in Spain and Portugal": first_weekday(year, 5, 6),
        "Mother's Day in Germany, Austria, Switzerland, Italy, the USA and many other countries": (
            first_weekday(year, 5, 6, week=2)
        ),
        "Father's Day in Germany (Ascension Day)": sunday + timedelta(days=39),
        "Mother's Day in France": french,
        "Father's Day in the United Kingdom, France, the USA and many other countries": (
            first_weekday(year, 6, 6, week=3)
        ),
        "Thanksgiving in the USA": thanksgiving,
        "Black Friday": thanksgiving + timedelta(days=1),
        "First Sunday of Advent": first_weekday(year, 12, 3) - timedelta(days=4),
    }
