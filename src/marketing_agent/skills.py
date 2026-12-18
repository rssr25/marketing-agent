"""Style skills: Markdown instruction files (the Agent Skills ``SKILL.md`` format) that shape how the Writer
writes. Point ``style.skills`` at a skill folder or file, for example a pinned checkout of
https://github.com/mankidev/antialgorithm. Only the instructions are read; no code from the skill runs."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from marketing_agent.errors import ConfigError

MAX_SKILL_CHARS = 20_000


@dataclass
class StyleSkill:
    name: str
    description: str
    instructions: str
    path: Path


def _split_frontmatter(text: str) -> tuple[dict[str, object], str]:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            meta = yaml.safe_load(text[3:end]) or {}
            body = text[end + 4 :].lstrip("\n")
            return (meta if isinstance(meta, dict) else {}), body
    return {}, text


def load_skill(path: Path) -> StyleSkill:
    file = path / "SKILL.md" if path.is_dir() else path
    if not file.exists():
        raise ConfigError(
            f"style skill not found: {file}. Clone or copy the skill there (for antialgorithm: "
            "git clone https://github.com/mankidev/antialgorithm <path>), or remove it from style.skills"
        )
    meta, body = _split_frontmatter(file.read_text(encoding="utf-8"))
    if len(body) > MAX_SKILL_CHARS:
        raise ConfigError(f"style skill {file} is longer than {MAX_SKILL_CHARS} characters")
    fallback = file.parent.name if file.name == "SKILL.md" else file.stem
    name = str(meta.get("name") or fallback)
    return StyleSkill(name=name, description=str(meta.get("description", "")), instructions=body, path=file)


def load_skills(paths: list[Path]) -> list[StyleSkill]:
    return [load_skill(p) for p in paths]


def skills_prompt(skills: list[StyleSkill]) -> str:
    if not skills:
        return ""
    blocks = [
        "The following style skills apply to all creative choices you make (wording, angle, structure). "
        "They never override facts, legal text, required links or the channel limits."
    ]
    for skill in skills:
        blocks.append(f'<style_skill name="{skill.name}">\n{skill.instructions.strip()}\n</style_skill>')
    return "\n\n".join(blocks)
