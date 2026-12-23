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
        today = date.fromisoformat(ctx.get("today", date.today().isoformat())[:10])  # "2027-03-02 Tuesday"
        language = (ctx.get("languages") or ["en"])[0]
        product = ctx.get("product", "our product")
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
                "intent": f"Share what makes {product} worth trying",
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
        product = ctx.get("product", "")
        if item.get("kind") == "email_campaign":
            # The call to action is a button: the link is not repeated in the text.
            body = f"{intent}.\n\n{brief.get('angle', '')}".strip()
            return {
                "subject": f"{product}: {intent}"[:80],
                "preheader": intent[:90],
                "headline": intent[:60],
                "body_markdown": body,
                "cta_label": f"Open {product}"[:40] if url else "",
                "sign_off": f"The {product} team",
                "footer_note": f"You get this email because you asked for news about {product}.",
                "asset_ids": [],
            }
        if item.get("kind") == "retention_message":
            template = ctx.get("template", {})
            channel = template.get("channel")
            names = [v["name"] for v in template.get("variables", [])]
            greeting = f"Hi {{{{ {names[0]} }}}}, " if names else ""
            text = f"{greeting}{template.get('says') or intent}."
            button = bool(url) and channel in ("email", "in_app")
            if url and not button and channel != "push":
                text += f" {url}"
            limit = int(template.get("max_body") or 300)
            title = "" if channel == "sms" else str(template.get("program_name", ""))
            email = channel == "email"
            return {
                "title": title[: int(template.get("max_title") or 50)],
                "preheader": "",
                "headline": str(template.get("program_name", "")) if email else "",
                "body": text[:limit],
                "cta_label": f"Open {product}"[:40] if button else "",
                "sign_off": f"The {product} team" if email else "",
                "footer_note": f"You get this email because you use {product}." if email else "",
            }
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

    # ------------------------------------------------------------------ onboarding

    def _onboarding_profile(self, ctx: dict[str, Any]) -> dict[str, Any]:
        sources = ctx.get("sources", [])
        own: dict[str, Any] = next(
            (s for s in sources if s.get("kind") == "description"), sources[0] if sources else {}
        )
        # The capitalised words the text starts with: "Lantern is a small bike light" is about Lantern.
        text = (own.get("text") or "").strip()
        start = re.match(r"(?:(?:The|A|An|Our) )?([A-Z][\w-]*(?: [A-Z][\w-]*)*)", text)
        name = own.get("title") or (start[1] if start else "Our product")
        websites = [s["ref"] for s in sources if s.get("kind") == "website"]
        facts = []
        for source in sources[:5]:
            sentence = re.split(r"(?<=[.!?])\s", (source.get("text") or "").strip(), maxsplit=1)[0]
            if sentence:
                label = (
                    "description" if source["kind"] == "description" else f"{source['kind']} {source['ref']}"
                )
                facts.append({"text": sentence[:300], "source": label})
        return {
            "language": "English",
            "name": name,
            "one_liner": facts[0]["text"] if facts else "",
            "description": (own.get("text") or "")[:600],
            "organization": {"name": "", "website": websites[0] if websites else ""},
            "languages": ["en"],
            "timezone": "Europe/Berlin",
            "links": {"home": websites[0]} if websites else {},
            "facts": facts,
            "audiences": [
                {
                    "key": "users",
                    "name": "People who use the product",
                    "who": "everyone who signs up",
                    "role": "user",
                    "message": "It solves their problem quickly.",
                    "reach": ["linkedin", "newsletter"],
                }
            ],
            "usage": {
                "value": "Their problem solved quickly.",
                "first_value": "The first task finished.",
                "rhythm": "weekly",
                "channels": ["email, sent by the product"],
                "sends_already": [{"what": "sign-up confirmation", "to": "users", "channel": "email"}],
                "events": [{"name": "signed up", "details": "when"}],
            },
            "result": "sign-ups",
            "voice": "Friendly and plain.",
            "open_questions": [
                {
                    "id": "goal",
                    "question": "What do you want to achieve in the next year, in numbers if you have them?",
                    "why": "Goals decide which audiences and channels come first.",
                    "priority": 1,
                },
                {
                    "id": "dates",
                    "question": "Which dates matter: launch, deadlines, the busiest weeks?",
                    "why": "Fixed dates become the moments of the plan.",
                    "priority": 1,
                },
                {
                    "id": "data",
                    "question": "Which numbers can you export, such as sign-ups by source?",
                    "why": "Without them the plan cannot learn what works.",
                    "priority": 2,
                },
            ],
        }

    def _onboarding_facts(self, ctx: dict[str, Any]) -> dict[str, Any]:
        return {"lines": [{"id": line["id"]} for line in ctx.get("lines", [])]}

    def _onboarding_answers(self, ctx: dict[str, Any]) -> dict[str, Any]:
        profile = dict(ctx.get("profile", {}))
        answers = ctx.get("new_answers", [])
        said = [a["answer"][:300] for a in answers if not a.get("skipped")]
        profile["internal"] = [*profile.get("internal", []), *said]
        profile["open_questions"] = []
        return profile

    def _onboarding_retention(self, ctx: dict[str, Any]) -> dict[str, Any]:
        profile = ctx.get("profile", {})
        audience = next(iter(a["key"] for a in profile.get("audiences", [])), "users")
        return {
            "headline": "One email that helps with the first task",
            "retained": "Someone is kept when they finish a task every week.",
            "stages": [
                {"audience": audience, "stage": "signed up, nothing finished",
                 "how_to_tell": "no finished task", "what_happens": "Some never start (an assumption).",
                 "lever": "message", "why": "A nudge can show the first step."},
            ],
            "programs": [
                {"name": "First task", "audience": audience, "stage": "signed up, nothing finished",
                 "need": "To see how the first task works.",
                 "trigger": "two days after signing up, no task finished",
                 "events": ["signed up", "task finished"], "channel": "email",
                 "messages": [{"when": "day 2", "says": "How to finish the first task."}],
                 "variables": [{"name": "first_name", "means": "the first name they gave",
                                "example": "Alex"}],
                 "limits": "once; not after a finished task", "consent": "opt-in at sign-up",
                 "hypothesis": "If we show the first step, more people finish one.",
                 "metric": "share who finish a task within 7 days", "holdout_percent": 10, "priority": 1},
            ],
            "not_sending": [{"message": "A weekly digest", "why": "Nothing new happens each week."}],
            "product_changes": [],
            "unknowns": ["Where people stop: a count per step would tell."],
        }  # fmt: skip

    def _onboarding_plan(self, ctx: dict[str, Any]) -> dict[str, Any]:
        profile = ctx.get("profile", {})
        today = date.fromisoformat(ctx.get("today", date.today().isoformat())[:10])  # "2027-03-02 Tuesday"
        audience = next(iter(a["key"] for a in profile.get("audiences", [])), "users")
        name = profile.get("name") or "the product"
        link = next(iter(profile.get("links", {})), None)
        return {
            "headline": "First the people who need it, then those who pass it on",
            "strategy": f"Reach {audience} first, on LinkedIn and through a newsletter, and ask "
            f"partners to pass {name} on.",
            "channels": [
                {"name": "linkedin", "kind": "social", "network": "linkedin", "audiences": [audience],
                 "why": "Where the audience already reads about this topic.", "cadence": "two posts a week"},
                {"name": "newsletter", "kind": "email", "network": "email", "audiences": [audience],
                 "why": "People who opted in hear about each step.", "cadence": "every two weeks"},
                {"name": "local-press", "kind": "press", "network": "newspaper", "audiences": [audience],
                 "why": "One story reaches people the team does not know yet."},
            ],
            "themes": [
                {"name": "How it works", "why": "People try what they understand.",
                 "first_line": f"What {name} does, in one minute:"},
                {"name": "Questions we get", "why": "One person asks, many wonder."},
            ],
            "phases": [
                {"name": "launch", "start": today.isoformat(),
                 "end": (today + timedelta(days=90)).isoformat(),
                 "goal": "Get the first sign-ups.", "why": "Nothing else works before people know it exists.",
                 "channels": ["linkedin", "newsletter"],
                 "weekly_budget": {"social_post": 2, "email_campaign": 1, "outreach": 1}},
            ],
            "moments": [
                {"id": "introduce", "date": (today + timedelta(days=14)).isoformat(), "time": "09:30",
                 "title": f"Introducing {name}", "brief": f"Say what {name} is and who it is for.",
                 "why": "The first post sets what people remember.", "channels": ["linkedin"],
                 "cta_link": link},
            ],
            "metrics": [{"name": "sign-ups by source", "how": "export of the sign-ups, by referral source"}],
            "needs": [
                {"what": "Photos of the product in use", "why": "Posts with real pictures get noticed.",
                 "impact": "medium", "category": "content"},
            ],
        }  # fmt: skip
