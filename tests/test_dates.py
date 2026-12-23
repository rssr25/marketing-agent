"""Dates in texts: found in every language the footer speaks, and checked against their weekday."""

from __future__ import annotations

from datetime import date

import pytest

from marketing_agent.dates import day_name, distance, easter, extract_dates, moving_days, wrong_weekdays
from marketing_agent.languages import LANGUAGES

REF = date(2027, 3, 2)


def test_extract_dates_many_formats():
    text = (
        "Start 2027-12-01, Frist 24.12.2027, kurz 3.12., am 1. Dezember, on December 5th, 2027, "
        "on 6 December, em 7 de dezembro de 2027. Version 1.5 and 10.30 Uhr are not dates."
    )
    found = {d for _, d in extract_dates(text, REF)}
    assert found == {date(2027, 12, d) for d in (1, 24, 3, 5, 6, 7)} | {date(2027, 12, 1)}


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("Rendez-vous le 6 décembre 2027.", date(2027, 12, 6)),
        ("Ci vediamo il 6 dicembre 2027.", date(2027, 12, 6)),
        ("Tot 6 december 2027.", date(2027, 12, 6)),
        ("Do zobaczenia 6 grudnia 2027.", date(2027, 12, 6)),
        ("6 Eylül 2027 tarihinde.", date(2027, 9, 6)),
        ("Nähdään 6. joulukuuta 2027.", date(2027, 12, 6)),
        ("Offer ends 12/24/2027.", date(2027, 12, 24)),
        ("Offre valable jusqu'au 24/12/2027.", date(2027, 12, 24)),
    ],
)
def test_dates_are_found_in_many_languages(text, day):
    assert [d for _, d in extract_dates(text, REF)] == [day]


def test_numbers_with_a_slash_are_dates_only_with_a_year():
    assert extract_dates("Open 24/7, about 1/2 off", REF) == []
    assert [d for _, d in extract_dates("See you on 5/6/2027.", REF)] == [date(2027, 6, 5), date(2027, 5, 6)]


def test_year_inferred_near_reference():
    assert extract_dates("am 2. Januar", date(2027, 12, 20))[0][1] == date(2028, 1, 2)


@pytest.mark.parametrize(
    "text",
    [
        "Saturday, 2 January 2027 at 10:00",
        "Samstag, den 2. Januar 2027",
        "le samedi 2 janvier 2027",
        "el sábado 2 de enero de 2027",
        "w sobotę 2 stycznia 2027",
        "lauantaina 2. tammikuuta 2027",
        "cumartesi 2 ocak 2027",
        "Samstag, 02.01.2027",
        "2 January 2027 (Saturday)",
        "Saturday and Sunday, 2 and 3 January 2027",
        "Open every Saturday. 3 January 2027 is the last day.",
        "Thursday, 5/6/2027",  # 6 May in the USA
    ],
)
def test_a_right_weekday_is_left_alone(text):
    assert wrong_weekdays(text, REF) == []


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("See you on Saturday, 3 January 2027!", "Saturday, 3 January 2027"),
        ("Am Sonntag, den 2. Januar 2027", "Sonntag, den 2. Januar 2027"),
        ("el domingo 2 de enero de 2027", "domingo 2 de enero de 2027"),
        ("2 January 2027 (Sunday)", "2 January 2027 (Sunday)"),
        ("w niedzielę 2 stycznia 2027", "niedzielę 2 stycznia 2027"),
    ],
)
def test_a_wrong_weekday_is_found(text, said):
    [(phrase, value)] = wrong_weekdays(text, REF)
    assert phrase == said
    assert value.year == 2027


def test_every_language_with_months_has_its_weekdays():
    for code, known in LANGUAGES.items():
        assert len(known.get("weekdays", [])) == (7 if "months" in known else 0), code


def test_how_far_away_a_day_is():
    assert day_name(date(2027, 1, 30)) == "Saturday 30 January 2027"
    assert distance(date(2027, 1, 30), date(2026, 12, 28)) == "in 33 days"
    assert [distance(date(2027, 3, d), REF) for d in (1, 2, 3)] == ["yesterday", "today", "tomorrow"]
    assert distance(date(2027, 2, 27), REF) == "3 days ago"


def test_days_that_move_from_year_to_year():
    days = {name: value.isoformat() for name, value in moving_days(2027).items()}
    assert days["Mother's Day in the United Kingdom and Ireland"] == "2027-03-07"
    assert days["Mother's Day in Spain and Portugal"] == "2027-05-02"
    assert days["Mother's Day in France"] == "2027-05-30"
    assert days["Father's Day in Germany (Ascension Day)"] == "2027-05-06"
    assert (days["Thanksgiving in the USA"], days["Black Friday"]) == ("2027-11-25", "2027-11-26")
    assert [moving_days(y)["First Sunday of Advent"].isoformat() for y in (2022, 2026, 2027, 2028)] == [
        "2022-11-27",
        "2026-11-29",
        "2027-11-28",
        "2028-12-03",
    ]
    assert moving_days(2023)["Mother's Day in France"] == date(2023, 6, 4)  # not on Pentecost, 28 May


def test_easter():
    assert [easter(y).isoformat() for y in (2024, 2025, 2026, 2027)] == [
        "2024-03-31",
        "2025-04-20",
        "2026-04-05",
        "2027-03-28",
    ]
