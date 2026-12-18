"""Helpers shared by the agents: prompt templates, language names, JSON context blocks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

_env = Environment(
    loader=FileSystemLoader(str(Path(__file__).parent / "prompts")),
    autoescape=False,  # prompts are plain text, never HTML  # noqa: S701
    undefined=StrictUndefined,
    trim_blocks=False,
    keep_trailing_newline=True,
)

LANGUAGE_NAMES = {
    "de": "German",
    "en": "English",
    "pt": "Portuguese",
    "fr": "French",
    "es": "Spanish",
    "it": "Italian",
    "nl": "Dutch",
    "pl": "Polish",
    "tr": "Turkish",
}


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


def render_prompt(name: str, **values: Any) -> str:
    return _env.get_template(f"{name}.md.j2").render(**values).strip()


def context_block(data: dict[str, Any]) -> str:
    return "<context>\n" + json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n</context>"
