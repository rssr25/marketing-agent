"""The code is for any product: what belongs to one of the examples stays in that example's folder."""

from __future__ import annotations

import re
from pathlib import Path

import marketing_agent

SOURCE = Path(marketing_agent.__file__).parent
ONE_EXAMPLE = re.compile(
    r"advent|kalender|teacher|lehrer|lehrkr|school|schule|schül|pupil|student|classroom|puzzle", re.IGNORECASE
)


def test_nothing_in_the_code_is_about_one_example():
    found = []
    for path in SOURCE.rglob("*"):
        inside = path.relative_to(SOURCE)
        if inside.parts[0] == "examples" or path.suffix not in {
            ".py",
            ".j2",
            ".html",
            ".js",
            ".css",
            ".yaml",
        }:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            # cli.py names the example, and the Sundays before Christmas are in everyone's calendar.
            line = line.replace("ki-adventskalender", "").replace("Sunday of Advent", "")
            if ONE_EXAMPLE.search(line):
                found.append(f"{inside}:{number}: {line.strip()}")
    assert found == []
