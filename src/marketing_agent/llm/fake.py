"""A deterministic, offline provider for demos, tests and dry runs.

It reads the ``ROLE:`` line and the ``<context>`` JSON that every agent prompt carries and returns plausible,
schema-valid answers without calling any network. Scripted answers can be supplied per role::

    providers:
      offline:
        type: fake
        options:
          responses:
            writer: ['{"text": "Hello", "hashtags": [], "asset_ids": []}']
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from marketing_agent.config import LLMProviderConfig
from marketing_agent.llm import LLMMessage, LLMProvider, LLMResponse

_ROLE = re.compile(r"^ROLE:\s*(\w+)", re.MULTILINE)
_CONTEXT = re.compile(r"<context>\s*(.*?)\s*</context>", re.DOTALL)


class FakeProvider(LLMProvider):
    def __init__(self, name: str, config: LLMProviderConfig) -> None:
        super().__init__(name, config)
        scripted = config.options.get("responses", {})
        self._queue: dict[str, list[str]] = defaultdict(list, {k: list(v) for k, v in scripted.items()})
        self.calls: list[dict[str, Any]] = []

    def check(self) -> list[str]:
        return []

    def complete(
        self,
        *,
        system: str,
        messages: list[LLMMessage],
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        role_match = _ROLE.search(system)
        role = role_match.group(1) if role_match else "unknown"
        user = messages[0].content if messages else ""
        ctx_match = _CONTEXT.search(user)
        context: dict[str, Any] = {}
        if ctx_match:
            try:
                context = json.loads(ctx_match.group(1))
            except json.JSONDecodeError:
                context = {}
        self.calls.append({"role": role, "context": context, "system": system, "messages": messages})
        if self._queue.get(role):
            return LLMResponse(text=self._queue[role].pop(0), model="fake")
        handler = getattr(self, f"_{role}", None)
        payload = handler(context) if handler else {"ok": True}
        return LLMResponse(text=json.dumps(payload, ensure_ascii=False), model="fake")

    # ------------------------------------------------------------------ roles

    def _planner(self, ctx: dict[str, Any]) -> dict[str, Any]:
        actions: list[dict[str, Any]] = []
        budget = ctx.get("budget_remaining", {})
        today = date.fromisoformat(ctx.get("today", date.today().isoformat()))
        language = (ctx.get("languages") or ["en"])[0]
        program = ctx.get("program", "our program")
        allowed = set(ctx.get("phase", {}).get("channels") or [])
        proposed: set[str] = set()
        for channel in ctx.get("channels", []):
            if allowed and channel["name"] not in allowed:
                continue
            kind = "social_post" if channel["kind"] == "social" else "email_campaign"
            if budget.get(kind, 0) <= 0 or kind in proposed:
                continue
            when = datetime.combine(today + timedelta(days=1), datetime.min.time()).replace(hour=10)
            action: dict[str, Any] = {
                "kind": kind,
                "channel": channel["name"],
                "language": channel.get("language") or language,
                "scheduled_for": when.isoformat(),
                "intent": f"Share what makes {program} worth joining",
                "angle": "one concrete detail from the facts",
                "reason": "weekly budget for this phase is not used up yet",
                "cta_link": next(iter(ctx.get("links", {})), None),
            }
            if kind == "email_campaign":
                audiences = channel.get("audiences") or []
                if not audiences:
                    continue
                action["audience"] = audiences[0]
            actions.append(action)
            budget[kind] = budget.get(kind, 0) - 1
            proposed.add(kind)
        return {"actions": actions, "notes": "offline planner"}

    def _writer(self, ctx: dict[str, Any]) -> dict[str, Any]:
        item = ctx.get("item", {})
        brief = item.get("brief", {})
        intent = brief.get("intent", "An update")
        url = item.get("cta_url") or ""
        program = ctx.get("program", "")
        if item.get("kind") == "email_campaign":
            body = f"{intent}.\n\n{brief.get('angle', '')}\n\n[{program}]({url})" if url else f"{intent}."
            return {"subject": f"{program}: {intent}"[:80], "preheader": intent[:90], "body_markdown": body}
        if item.get("kind") == "outreach":
            return {
                "recipient": brief.get("notes") or "partner organisation",
                "subject": intent[:80],
                "body_markdown": f"Hello,\n\n{intent}.\n\n{url}",
            }
        limit = int(item.get("max_length") or 280)
        text = f"{intent}. {url}".strip()
        return {"text": text[:limit], "hashtags": ctx.get("hashtags", [])[:2], "asset_ids": []}

    def _checker(self, ctx: dict[str, Any]) -> dict[str, Any]:
        return {"issues": []}

    def _scout(self, ctx: dict[str, Any]) -> dict[str, Any]:
        candidates = []
        for result in ctx.get("results", []):
            candidates.append(
                {
                    "name": result.get("title", "Untitled")[:120],
                    "category": "other",
                    "url": result.get("url", ""),
                    "audience": "",
                    "how_to": "",
                    "evidence": [result.get("url", "")],
                    "relevance": 3,
                    "notes": result.get("snippet", "")[:300],
                }
            )
        return {"candidates": candidates}

    def _analyst(self, ctx: dict[str, Any]) -> dict[str, Any]:
        published = ctx.get("published", {})
        total = sum(published.values()) if isinstance(published, dict) else 0
        return {
            "summary": f"{total} item(s) were published in this period.",
            "highlights": [],
            "recommendations": [],
        }
