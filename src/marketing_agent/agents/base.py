"""Helpers shared by the agents: prompt templates, JSON context blocks, and what a draft is judged by."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from marketing_agent.dates import day_name, distance, extract_dates
from marketing_agent.knowledge import KnowledgeBase

_env = Environment(
    loader=FileSystemLoader(str(Path(__file__).parent / "prompts")),
    autoescape=False,  # prompts are plain text, never HTML  # noqa: S701
    undefined=StrictUndefined,
    trim_blocks=False,
    keep_trailing_newline=True,
)


def render_prompt(name: str, **values: Any) -> str:
    return _env.get_template(f"{name}.md.j2").render(**values).strip()


def timing(kb: KnowledgeBase, goes_out: datetime) -> dict[str, Any]:
    """When a message reaches people (local time), and how far away the days it may name are by then. Models
    call a day five weeks away "this weekend" when nobody does the sum for them."""
    day = goes_out.date()
    days = {value: key.replace("_", " ") for key, value in kb.facts.dates.items()}
    for phrase, value in extract_dates(kb.prose(), day):
        days.setdefault(value, phrase)
    near = [value for value in sorted(days) if -30 <= (value - day).days <= 200]
    return {
        "goes_out": f"{day_name(day)}, {goes_out:%H:%M}",
        "days_seen_from_then": {day_name(value): f"{distance(value, day)} ({days[value]})" for value in near},
    }


def public_brief(brief: dict[str, Any] | None) -> dict[str, Any]:
    """What a text is to say, without the planner's reason: that one is about the business, for the team."""
    return {key: value for key, value in (brief or {}).items() if key != "reason"}


def context_block(data: dict[str, Any]) -> str:
    return "<context>\n" + json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n</context>"
