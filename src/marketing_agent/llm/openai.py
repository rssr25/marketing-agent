"""OpenAI Chat Completions, and any server that speaks the same API (Azure OpenAI, Ollama, vLLM, LM Studio,
OpenRouter, Mistral, ...)."""

from __future__ import annotations

from typing import Any

from marketing_agent.config import LLMProviderConfig
from marketing_agent.errors import AdapterError, LLMError, ReplyCutOff
from marketing_agent.http import make_client, request
from marketing_agent.llm import LLMMessage, LLMProvider, LLMResponse


class OpenAICompatibleProvider(LLMProvider):
    """Options (under ``options:``):

    * ``token_param``: ``max_tokens`` (default here) or ``max_completion_tokens``
    * ``auth_header``: ``bearer`` (default) or ``api-key`` (Azure)
    * ``headers`` / ``query``: extra request headers and query parameters (e.g. Azure ``api-version``)
    * ``body``: extra JSON fields merged into each request
    """

    default_base_url: str | None = None
    default_token_param = "max_tokens"  # noqa: S105 - a parameter name, not a secret

    def __init__(self, name: str, config: LLMProviderConfig) -> None:
        super().__init__(name, config)
        base = config.base_url or self.default_base_url
        if not base:
            raise LLMError(f"llm provider {name!r} needs base_url")
        if not config.model:
            raise LLMError(f"llm provider {name!r} needs model")
        self.base_url = base.rstrip("/")
        self.model = config.model
        opts = config.options
        headers: dict[str, str] = dict(opts.get("headers", {}))
        if config.api_key:
            if opts.get("auth_header", "bearer") == "api-key":
                headers["api-key"] = config.api_key
            else:
                headers["Authorization"] = f"Bearer {config.api_key}"
        self._query: dict[str, str] = dict(opts.get("query", {}))
        self._token_param = str(opts.get("token_param", self.default_token_param))
        self._extra_body: dict[str, Any] = dict(opts.get("body", {}))
        self._client = make_client(timeout=config.timeout_seconds, headers=headers)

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
            "messages": [{"role": "system", "content": system}]
            + [{"role": m.role, "content": m.content} for m in messages],
            self._token_param: max_tokens or self.config.max_tokens,
        }
        temp = temperature if temperature is not None else self.config.temperature
        if temp is not None:
            body["temperature"] = temp
        body.update(self._extra_body)
        try:
            response = request(
                self._client,
                "POST",
                f"{self.base_url}/chat/completions",
                json=body,
                params=self._query or None,
                retries=3,
                service=self.name,
            )
        except AdapterError as exc:
            raise LLMError(str(exc), status=exc.status) from exc
        data = response.json()
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"{self.name}: unexpected response shape") from exc
        usage = data.get("usage") or {}
        finish = choice.get("finish_reason")
        if finish == "length":
            reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
            spent = f", {reasoning} of them on reasoning" if reasoning else ""
            raise ReplyCutOff(
                f"{self.name}: the reply was cut off at the limit of {body[self._token_param]} tokens"
                f"{spent}; raise max_tokens for this provider"
            )
        if not text:
            raise LLMError(f"{self.name} returned an empty reply (finish_reason={finish})")
        return LLMResponse(
            text=text,
            model=data.get("model", self.model),
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
        )

    def models(self) -> list[str]:
        return [str(entry["id"]) for entry in self._listed()]

    def _listed(self) -> list[dict[str, Any]]:
        try:
            response = request(
                self._client,
                "GET",
                f"{self.base_url}/models",
                params=self._query or None,
                retries=1,
                service=self.name,
            )
        except AdapterError as exc:
            raise LLMError(str(exc), status=exc.status) from exc
        return [entry for entry in response.json().get("data") or [] if entry.get("id")]


class OpenAIProvider(OpenAICompatibleProvider):
    default_base_url = "https://api.openai.com/v1"
    default_token_param = "max_completion_tokens"  # noqa: S105


class OpenRouterProvider(OpenAICompatibleProvider):
    """OpenRouter: one key for models from many vendors. ``model`` is an OpenRouter model id."""

    default_base_url = "https://openrouter.ai/api/v1"

    def models(self) -> list[str]:
        """Those that answer in text, right away."""
        return [
            str(entry["id"])
            for entry in self._listed()
            if not str(entry["id"]).endswith(":batch")
            and "text" in (entry.get("architecture") or {}).get("output_modalities", ["text"])
        ]
