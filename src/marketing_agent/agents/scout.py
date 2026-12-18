"""The Scout searches the web for places to reach the audience and proposes them as candidates. It never
contacts anyone and never adds addresses to a mailing list; people review candidates in the dashboard."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field
from sqlalchemy import select

from marketing_agent import audit
from marketing_agent.agents.base import context_block, render_prompt
from marketing_agent.app import App
from marketing_agent.db import CandidateRow
from marketing_agent.errors import ConfigError
from marketing_agent.llm import complete_json
from marketing_agent.search import SearchResult, build_search

BATCH = 15


class Candidate(BaseModel):
    name: str
    category: Literal["listing", "association", "newsletter", "event", "partner", "media", "creator", "other"]
    url: str
    audience: str = ""
    how_to: str = ""
    evidence: list[str] = Field(default_factory=list)
    relevance: int = Field(default=3, ge=1, le=5)
    notes: str = ""


class ScoutOutput(BaseModel):
    candidates: list[Candidate] = Field(default_factory=list)


@dataclass
class ScoutRun:
    searched: int = 0
    results: int = 0
    added: list[str] = field(default_factory=list)
    rejected: int = 0


def url_key(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().removeprefix("www.")
    return f"{host}{parts.path.rstrip('/')}".lower()


class Scout:
    def __init__(self, app: App) -> None:
        self.app = app

    def run(self, queries: list[str] | None = None) -> ScoutRun:
        provider = build_search(self.app.cfg)
        if provider is None:
            raise ConfigError("scout.search is not configured")
        queries = queries or self.app.cfg.scout.queries
        if not queries:
            raise ConfigError("scout.queries is empty")
        run = ScoutRun()
        seen: dict[str, SearchResult] = {}
        for query in queries:
            run.searched += 1
            for result in provider.search(query, self.app.cfg.scout.max_results_per_query):
                if result.url.startswith(("https://", "http://")):
                    seen.setdefault(url_key(result.url), result)
        results = list(seen.values())
        run.results = len(results)
        kb = self.app.kb
        system = render_prompt(
            "scout",
            program=kb.facts.program.name,
            audience=kb.facts.program.audience or "the program's audience",
            knowledge=kb.prompt_context(include_docs=False),
        )
        for start in range(0, len(results), BATCH):
            batch = results[start : start + BATCH]
            allowed = {url_key(r.url) for r in batch}
            payload = {
                "results": [{"title": r.title, "url": r.url, "snippet": r.snippet[:500]} for r in batch]
            }
            output = complete_json(
                self.app.llm.for_role("scout"), system=system, user=context_block(payload), schema=ScoutOutput
            )
            with self.app.db.session() as session:
                for cand in output.candidates:
                    key = url_key(cand.url)
                    if key not in allowed:
                        run.rejected += 1  # the model offered a URL that was not in the results
                        continue
                    if session.scalars(select(CandidateRow.id).where(CandidateRow.url_key == key)).first():
                        continue
                    evidence = [e for e in cand.evidence if url_key(e) in allowed] or [cand.url]
                    row = CandidateRow(
                        name=cand.name[:255],
                        category=cand.category,
                        url=cand.url,
                        url_key=key,
                        audience=cand.audience,
                        how_to=cand.how_to,
                        evidence=evidence,
                        relevance=cand.relevance,
                        notes=cand.notes,
                    )
                    session.add(row)
                    session.flush()
                    run.added.append(row.id)
                audit.record(
                    session, "agent:scout", "scout.batch", None, added=len(run.added), results=len(batch)
                )
        return run
