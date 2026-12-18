"""Web search for the Scout. Results are treated as untrusted data: only titles, URLs and snippets are passed
to the model, inside delimiters, and the Scout cannot take any action besides proposing candidates."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

from pydantic import BaseModel, Field

from marketing_agent.config import AppConfig
from marketing_agent.http import make_client, request


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str


class SearchProvider(ABC):
    Settings: ClassVar[type[BaseModel]]

    def __init__(self, settings: Any) -> None:
        self.settings = settings

    @abstractmethod
    def search(self, query: str, count: int) -> list[SearchResult]: ...


class BraveSettings(BaseModel):
    api_key: str
    country: str | None = None
    search_lang: str | None = None


class BraveSearch(SearchProvider):
    Settings = BraveSettings
    settings: BraveSettings

    def search(self, query: str, count: int) -> list[SearchResult]:
        params: dict[str, Any] = {"q": query, "count": min(count, 20)}
        if self.settings.country:
            params["country"] = self.settings.country
        if self.settings.search_lang:
            params["search_lang"] = self.settings.search_lang
        with make_client(
            timeout=20, headers={"X-Subscription-Token": self.settings.api_key, "Accept": "application/json"}
        ) as client:
            data = request(
                client,
                "GET",
                "https://api.search.brave.com/res/v1/web/search",
                params=params,
                service="brave",
            ).json()
        return [
            SearchResult(title=r.get("title", ""), url=r.get("url", ""), snippet=r.get("description", ""))
            for r in (data.get("web") or {}).get("results", [])
        ]


class TavilySettings(BaseModel):
    api_key: str
    search_depth: str = Field(default="basic", pattern="^(basic|advanced)$")


class TavilySearch(SearchProvider):
    Settings = TavilySettings
    settings: TavilySettings

    def search(self, query: str, count: int) -> list[SearchResult]:
        with make_client(timeout=30, headers={"Authorization": f"Bearer {self.settings.api_key}"}) as client:
            data = request(
                client,
                "POST",
                "https://api.tavily.com/search",
                json={
                    "query": query,
                    "max_results": min(count, 20),
                    "search_depth": self.settings.search_depth,
                },
                service="tavily",
            ).json()
        return [
            SearchResult(title=r.get("title", ""), url=r.get("url", ""), snippet=r.get("content", ""))
            for r in data.get("results", [])
        ]


class StaticSettings(BaseModel):
    results: list[dict[str, str]] = Field(default_factory=list)


class StaticSearch(SearchProvider):
    """Fixed results, for tests and for feeding in a hand-made list of leads."""

    Settings = StaticSettings
    settings: StaticSettings

    def search(self, query: str, count: int) -> list[SearchResult]:
        return [
            SearchResult(title=r.get("title", ""), url=r.get("url", ""), snippet=r.get("snippet", ""))
            for r in self.settings.results[:count]
        ]


def build_search(cfg: AppConfig) -> SearchProvider | None:
    from marketing_agent.registry import adapter_class, parse_settings

    conf = cfg.scout.search
    if conf is None or not conf.enabled:
        return None
    cls = adapter_class("search", conf.type)
    provider: SearchProvider = cls(parse_settings(cls, conf.settings, "scout.search.settings"))
    return provider
