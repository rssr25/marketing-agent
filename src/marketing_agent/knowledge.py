"""The knowledge base: the single source of truth every agent reads.

Layout of the knowledge directory::

    facts.yaml        required: organisation, product, links, dates, key facts
    voice.md          optional tone guide (voice.<lang>.md overrides per language)
    faq.md            optional
    claims.md         optional list of approved claims
    assets.yaml       optional media library (images people made once, agents reuse)
    docs/*.md         optional: more about the product and its audiences; texts may state what they say
    internal/*.md     optional: goals, numbers of the business, the marketing plan; only the planner reads it

Each of these documents is included in full up to a size limit. People own these files (ideally in git).
Agents never write to them. When a person confirms on the dashboard that a statement is true,
:func:`add_claim` puts it into claims.md; a picture they add goes into assets.yaml (:mod:`.pictures`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from marketing_agent.errors import ConfigError
from marketing_agent.models import MediaRef
from marketing_agent.utm import find_urls

MAX_DOC_CHARS = 12_000
NO_CLAIMS = "(none yet)"


class Organization(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    imprint_url: str | None = None
    privacy_url: str | None = None
    contact_email: str | None = None
    address: str | None = None


class Product(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    description: str = ""
    audience: str = ""


class Facts(BaseModel):
    model_config = ConfigDict(extra="allow")

    organization: Organization
    product: Product
    links: dict[str, str] = Field(default_factory=dict)
    dates: dict[str, date] = Field(default_factory=dict)
    facts: list[str] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _program(cls, data: Any) -> Any:
        """``program`` is what this file called the product at first."""
        if isinstance(data, dict) and "program" in data and "product" not in data:
            return {("product" if key == "program" else key): value for key, value in data.items()}
        return data

    @field_validator("links")
    @classmethod
    def _https(cls, value: dict[str, str]) -> dict[str, str]:
        for key, url in value.items():
            if not url.startswith(("https://", "http://")):
                raise ValueError(f"links.{key} must be an absolute URL")
        return value


class Asset(BaseModel):
    id: str
    url: str
    alt: str | dict[str, str] = ""
    tags: list[str] = Field(default_factory=list)
    channels: list[str] = Field(default_factory=list)
    ai_generated: bool = False

    def alt_for(self, language: str) -> str:
        if isinstance(self.alt, dict):
            return self.alt.get(language) or next(iter(self.alt.values()), "")
        return self.alt

    def media(self, language: str) -> MediaRef:
        """The picture as a message in ``language`` carries it."""
        alt = self.alt_for(language)
        return MediaRef(url=self.url, alt=alt, asset_id=self.id, ai_generated=self.ai_generated)


# 2,300 and 2.300 and 2 300, 135.50, 60% and 60 %; no part of a word or an address.
_FIGURE = re.compile(
    r"(?<![\w.,=/-])(\d{1,3}(?:[ .,'\u2019\u00a0\u202f]\d{3})+(?!\d)|(\d+)(?:[.,]\d+)?)(\s?%)?(?!\w)"
)
_YEAR = re.compile(r"(?:19|20)\d\d")


def _figures(text: str) -> dict[str, str]:
    """The numbers in a text that say something: percentages, and what is 100 or more (so no day, 15.10., and
    no time, 18.30). By their digits, however a language writes them; the value is how the text does."""
    found = {}
    for match in _FIGURE.finditer(text):
        digits = re.sub(r"\D", "", match[1])
        if match[3]:
            found[digits + "%"] = match[0]
        elif int(match[2] or digits) >= 100:
            found[digits] = match[0]
    return found


def given_away(text: str, *, public: str, internal: str) -> list[str]:
    """The numbers in ``text`` that stand in ``internal`` and not in ``public``: only the team knows them."""
    secret = _figures(internal).keys() - _figures(public).keys()
    said = _figures(text).items()
    return [written for digits, written in said if digits in secret and not _YEAR.fullmatch(written)]


@dataclass
class KnowledgeBase:
    root: Path
    facts: Facts
    voice: dict[str, str] = field(default_factory=dict)  # "" key = default
    faq: str = ""
    claims: str = ""
    assets: list[Asset] = field(default_factory=list)
    docs: dict[str, str] = field(default_factory=dict)
    internal: dict[str, str] = field(default_factory=dict)  # for planning only, see prompt_context

    # ------------------------------------------------------------------ queries

    def link(self, key_or_url: str | None) -> str | None:
        if not key_or_url:
            return None
        if key_or_url.startswith(("https://", "http://")):
            return key_or_url
        return self.facts.links.get(key_or_url)

    def known_urls(self) -> set[str]:
        urls = set(self.facts.links.values())
        org = self.facts.organization
        urls.update(u for u in (org.imprint_url, org.privacy_url) if u)
        urls.update(a.url for a in self.assets)
        urls.update(find_urls(self.claims))
        return urls

    def known_dates(self) -> set[date]:
        return set(self.facts.dates.values())

    def prose(self) -> str:
        """Everything the files say in sentences: dates that are not listed under ``dates`` stand here."""
        return "\n".join([*self.facts.facts, self.claims, self.faq, *self.docs.values()])

    def gives_away(self, text: str) -> list[str]:
        """The numbers in ``text`` that stand in the internal files and nowhere else."""
        public = f"{self.facts.model_dump_json()}\n{self.prose()}"
        return given_away(text, public=public, internal="\n".join(self.internal.values()))

    def voice_for(self, language: str) -> str:
        return self.voice.get(language) or self.voice.get("", "")

    def asset(self, asset_id: str) -> Asset | None:
        return next((a for a in self.assets if a.id == asset_id), None)

    def facts_yaml(self) -> str:
        return yaml.safe_dump(self.facts.model_dump(mode="json"), sort_keys=False, allow_unicode=True)

    def prompt_context(self, *, docs: bool = True, internal: bool = False) -> str:
        """What an agent should know, as one delimited block of reference text. ``internal`` is for those who
        plan: goals, numbers of the business, where people stop. Who writes or checks a text never gets it, so
        that it neither ends up in public nor passes as a fact."""
        parts = ["<facts>", self.facts_yaml().strip(), "</facts>"]
        if self.claims:
            parts += ["<approved_claims>", self.claims.strip(), "</approved_claims>"]
        if self.faq:
            parts += ["<faq>", self.faq.strip(), "</faq>"]
        for name, text in sorted(self.docs.items()) if docs else []:
            parts += [f'<doc name="{name}">', text.strip(), "</doc>"]
        for name, text in sorted(self.internal.items()) if internal else []:
            parts += [f'<internal name="{name}">', text.strip(), "</internal>"]
        return "\n".join(parts)


def _read_text(path: Path) -> str:
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8")
    if len(text) > MAX_DOC_CHARS:
        text = text[:MAX_DOC_CHARS] + f"\n\n[... truncated, {len(text) - MAX_DOC_CHARS} more characters]"
    return text


def _read_docs(folder: Path) -> dict[str, str]:
    return {p.stem: _read_text(p) for p in sorted(folder.glob("*.md"))} if folder.is_dir() else {}


def load_knowledge(root: Path) -> KnowledgeBase:
    root = root.resolve()
    facts_file = root / "facts.yaml"
    if not facts_file.exists():
        raise ConfigError(f"knowledge base needs {facts_file}")
    try:
        raw = yaml.safe_load(facts_file.read_text(encoding="utf-8")) or {}
        facts = Facts.model_validate(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(f"cannot parse {facts_file}: {exc}") from exc
    except ValidationError as exc:
        raise ConfigError(f"invalid {facts_file}:\n{exc}") from exc

    voice: dict[str, str] = {}
    if (root / "voice.md").exists():
        voice[""] = _read_text(root / "voice.md")
    for path in sorted(root.glob("voice.*.md")):
        voice[path.stem.split(".", 1)[1].lower()] = _read_text(path)

    assets_file = root / "assets.yaml"
    assets = assets_in(assets_file.read_text(encoding="utf-8"), assets_file) if assets_file.exists() else []

    return KnowledgeBase(
        root=root,
        facts=facts,
        voice=voice,
        faq=_read_text(root / "faq.md"),
        claims=_read_text(root / "claims.md"),
        assets=assets,
        docs=_read_docs(root / "docs"),
        internal=_read_docs(root / "internal"),
    )


def assets_in(text: str, path: Path) -> list[Asset]:
    """The entries of a media library: a list, or one under ``assets``."""
    try:
        raw: Any = yaml.safe_load(text) or []
        if isinstance(raw, dict):
            raw = raw.get("assets") or []
        assets = [Asset.model_validate(entry) for entry in raw]
    except (yaml.YAMLError, ValidationError, TypeError) as exc:
        raise ConfigError(f"invalid {path}: {exc}") from exc
    if len({asset.id for asset in assets}) != len(assets):
        raise ConfigError(f"duplicate asset ids in {path}")
    return assets


def add_claim(root: Path, claim: str) -> None:
    """Add a statement a person vouches for to claims.md, where writer and checker read it from then on."""
    path = root / "claims.md"
    text = path.read_text(encoding="utf-8") if path.exists() else "# Approved claims\n"
    text = text.replace(NO_CLAIMS, "").rstrip()
    gap = "\n" if text.rsplit("\n", 1)[-1].startswith(("- ", "* ")) else "\n\n"
    text = f"{text}{gap}- {' '.join(claim.split())}\n"
    if len(text) > MAX_DOC_CHARS:
        raise ConfigError(
            f"{path.name} is full: only its first {MAX_DOC_CHARS:,} characters are read. Shorten it, or move "
            "some of it to a file in knowledge/docs."
        )
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"could not write {path}: {exc.strerror or exc}") from exc
