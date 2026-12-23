"""Anthropic Messages API (Claude). Talks HTTP directly; no SDK dependency."""

from __future__ import annotations

from typing import Any

from marketing_agent.config import LLMProviderConfig
from marketing_agent.errors import AdapterError, LLMError, ReplyCutOff
from marketing_agent.http import make_client, request
from marketing_agent.llm import LLMMessage, LLMProvider, LLMResponse

DEFAULT_MODEL = "claude-opus-5-6"
API_VERSION = "2023-06-01"


class AnthropicProvider(LLMProvider):
    def __init__(self, name: str, config: LLMProviderConfig) -> None:
        super().__init__(name, config)
        if not config.api_key:
            raise LLMError(f"llm provider {name!r} (anthropic) needs api_key")
        self.base_url = (config.base_url or "https://api.anthropic.com").rstrip("/")
        self.model = config.model or DEFAULT_MODEL
        self._client = make_client(
            timeout=config.timeout_seconds,
            headers={"x-api-key": config.api_key, "anthropic-version": API_VERSION},
        )

    def complete(
        self,
        *,
        system: str,
        messages: list[LLMMessage],
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens or self.config.max_tokens,
            "system": system,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
        }
        temp = temperature if temperature is not None else self.config.temperature
        if temp is not None:
            body["temperature"] = temp
        body.update(self.config.options)
        try:
            response = request(
                self._client,
                "POST",
                f"{self.base_url}/v1/messages",
                json=body,
                retries=3,
                service="anthropic",
            )
        except AdapterError as exc:
            raise LLMError(str(exc), status=exc.status) from exc
        data = response.json()
        if data.get("stop_reason") == "max_tokens":
            raise ReplyCutOff(
                f"anthropic: the reply was cut off at the limit of {body['max_tokens']} tokens; "
                "raise max_tokens for this provider"
            )
        text = "".join(
            block.get("text", "") for block in data.get("content", []) if block.get("type") == "text"
        )
        if not text:
            raise LLMError(f"anthropic returned no text (stop_reason={data.get('stop_reason')})")
        usage = data.get("usage") or {}
        return LLMResponse(
            text=text,
            model=data.get("model", self.model),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
        )

    def models(self) -> list[str]:
        try:
            response = request(
                self._client,
                "GET",
                f"{self.base_url}/v1/models",
                params={"limit": 1000},
                retries=1,
                service="anthropic",
            )
        except AdapterError as exc:
            raise LLMError(str(exc), status=exc.status) from exc
        return [str(entry["id"]) for entry in response.json().get("data") or []]
