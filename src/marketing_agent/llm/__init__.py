"""Language-model providers behind one small interface, plus structured (JSON) output with validation."""

from __future__ import annotations

import json
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ValidationError

from marketing_agent.config import AgentRole, AppConfig, LLMProviderConfig
from marketing_agent.errors import LLMError, ReplyCutOff

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


@dataclass
class LLMMessage:
    role: Literal["user", "assistant"]
    content: str


@dataclass
class LLMResponse:
    text: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


_IN_WORDS = {
    401: "the service of the language model does not accept the key",
    402: "the account at the service of the language model has no credit left",
    403: "the service of the language model does not let this key use the model",
    404: "the service does not know this model, or its address is wrong",
    429: "the service of the language model asks for a pause: too many requests, or the quota is used up",
}


def plain_error(exc: LLMError) -> str:
    """What went wrong with the model, in words, with the technical message in brackets."""
    words = _IN_WORDS.get(exc.status or 0)
    if words is None and (exc.status or 0) >= 500:
        words = "the service of the language model does not work right now; try again in a few minutes"
    return f"{words} ({exc})" if words else str(exc)


class LLMProvider(ABC):
    """Implement :meth:`complete`; everything else is shared."""

    def __init__(self, name: str, config: LLMProviderConfig) -> None:
        self.name = name
        self.config = config

    @abstractmethod
    def complete(
        self,
        *,
        system: str,
        messages: list[LLMMessage],
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMResponse: ...

    def check(self) -> list[str]:
        """Return a list of problems (empty if the provider looks usable). May call the network."""
        try:
            self.complete(
                system="Reply with the single word OK.", messages=[LLMMessage("user", "ping")], max_tokens=16
            )
        except ReplyCutOff:
            return []  # it answered, so key and model work; a reasoning model thinks past 16 tokens
        except LLMError as exc:
            return [plain_error(exc)]
        return []

    def models(self) -> list[str]:
        """The ids of the models this key may use, or nothing when the service keeps no list of them."""
        return []


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def extract_json(text: str) -> Any:
    """Parse the first JSON object in ``text``, tolerating code fences and stray prose around it."""
    cleaned = _FENCE.sub("", text.strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    if start == -1:
        raise ValueError("no JSON object found in the reply")
    depth, in_str, escape = 0, False, False
    for i in range(start, len(cleaned)):
        ch = cleaned[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(cleaned[start : i + 1])
    raise ValueError("unterminated JSON object in the reply")


def complete_json(
    provider: LLMProvider,
    *,
    system: str,
    user: str,
    schema: type[T],
    max_tokens: int | None = None,
    temperature: float | None = None,
    retries: int = 1,
) -> T:
    schema_text = json.dumps(schema.model_json_schema(), ensure_ascii=False)
    full_system = (
        f"{system}\n\n"
        "Respond with exactly one JSON object that validates against this JSON Schema. "
        "Do not add prose or code fences.\n"
        f"<json_schema>{schema_text}</json_schema>"
    )
    messages = [LLMMessage("user", user)]
    last_error = ""
    for attempt in range(retries + 1):
        response = provider.complete(
            system=full_system, messages=messages, max_tokens=max_tokens, temperature=temperature
        )
        try:
            return schema.model_validate(extract_json(response.text))
        except (ValueError, ValidationError) as exc:
            last_error = str(exc)[:1500]
            log.warning("%s returned invalid JSON (attempt %d): %s", provider.name, attempt + 1, last_error)
            messages = [
                *messages,
                LLMMessage("assistant", response.text),
                LLMMessage(
                    "user",
                    f"That reply was not valid: {last_error}\n"
                    "Reply again with only the corrected JSON object.",
                ),
            ]
    raise LLMError(f"{provider.name} did not return valid JSON: {last_error}")


def build_provider(name: str, config: LLMProviderConfig) -> LLMProvider:
    from marketing_agent.registry import adapter_class

    cls = adapter_class("llm", config.type)
    if not issubclass(cls, LLMProvider):
        raise LLMError(f"{cls.__name__} is not an LLMProvider")
    return cls(name, config)


class LLMRouter:
    """Hands each agent role the provider configured for it, creating providers once."""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._cache: dict[str, LLMProvider] = {}

    def for_role(self, role: AgentRole) -> LLMProvider:
        name = self.cfg.llm.provider_for(role)
        if name not in self._cache:
            self._cache[name] = build_provider(name, self.cfg.llm.providers[name])
        return self._cache[name]

    def all(self) -> dict[str, LLMProvider]:
        for name, conf in self.cfg.llm.providers.items():
            if name not in self._cache:
                self._cache[name] = build_provider(name, conf)
        return dict(self._cache)
