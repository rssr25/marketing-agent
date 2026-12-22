from __future__ import annotations

import json

import pytest
from pydantic import BaseModel

from marketing_agent.config import LLMProviderConfig
from marketing_agent.errors import LLMError, ReplyCutOff
from marketing_agent.llm import LLMMessage, complete_json, extract_json
from marketing_agent.llm.anthropic import AnthropicProvider
from marketing_agent.llm.fake import FakeProvider
from marketing_agent.llm.openai import OpenAICompatibleProvider, OpenAIProvider


class Out(BaseModel):
    a: int


def test_extract_json_variants():
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('```json\n{"a": 2}\n```') == {"a": 2}
    assert extract_json('Sure! {"a": 3, "s": "}"} done') == {"a": 3, "s": "}"}
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_complete_json_retries_with_the_error():
    provider = FakeProvider(
        "f", LLMProviderConfig(type="fake", options={"responses": {"x": ['{"a": "nope"}', '{"a": 5}']}})
    )
    result = complete_json(provider, system="ROLE: x", user="hi", schema=Out)
    assert result.a == 5
    second_call = provider.calls[1]["messages"]
    assert second_call[-1].role == "user" and "not valid" in second_call[-1].content


def test_complete_json_gives_up():
    provider = FakeProvider("f", LLMProviderConfig(type="fake", options={"responses": {"x": ["bad", "bad"]}}))
    with pytest.raises(LLMError, match="did not return valid JSON"):
        complete_json(provider, system="ROLE: x", user="hi", schema=Out)


def test_anthropic_request(respx_mock):
    route = respx_mock.post("https://api.anthropic.com/v1/messages").respond(
        json={
            "content": [{"type": "text", "text": "hello"}],
            "model": "claude-sonnet-5-5",
            "usage": {"input_tokens": 3, "output_tokens": 1},
        }
    )
    provider = AnthropicProvider("c", LLMProviderConfig(type="anthropic", api_key="sk", max_tokens=100))
    response = provider.complete(system="sys", messages=[LLMMessage("user", "hi")])
    req = route.calls[0].request
    assert req.headers["x-api-key"] == "sk" and req.headers["anthropic-version"] == "2023-06-01"
    body = json.loads(req.content)
    assert body["model"] == "claude-sonnet-5-5" and body["system"] == "sys" and body["max_tokens"] == 100
    assert "temperature" not in body
    assert response.text == "hello" and response.input_tokens == 3


def test_anthropic_errors_become_llm_errors(respx_mock):
    respx_mock.post("https://api.anthropic.com/v1/messages").respond(401, json={"error": "bad key"})
    provider = AnthropicProvider("c", LLMProviderConfig(type="anthropic", api_key="sk"))
    with pytest.raises(LLMError, match="401"):
        provider.complete(system="s", messages=[LLMMessage("user", "hi")])


def test_openai_uses_max_completion_tokens(respx_mock):
    route = respx_mock.post("https://api.openai.com/v1/chat/completions").respond(
        json={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
    )
    provider = OpenAIProvider("o", LLMProviderConfig(type="openai", api_key="k", model="some-model"))
    provider.complete(system="s", messages=[LLMMessage("user", "u")])
    body = json.loads(route.calls[0].request.content)
    assert body["max_completion_tokens"] == 4096
    assert body["messages"][0] == {"role": "system", "content": "s"}
    assert route.calls[0].request.headers["authorization"] == "Bearer k"


def test_openai_compatible_azure_style(respx_mock):
    route = respx_mock.post("https://azure.example/openai/deployments/d/chat/completions").respond(
        json={"choices": [{"message": {"content": "ok"}}]}
    )
    provider = OpenAICompatibleProvider(
        "az",
        LLMProviderConfig(
            type="openai_compatible",
            api_key="k",
            model="d",
            base_url="https://azure.example/openai/deployments/d",
            options={"auth_header": "api-key", "query": {"api-version": "2025-01-01"}},
        ),
    )
    provider.complete(system="s", messages=[LLMMessage("user", "u")])
    req = route.calls[0].request
    assert req.headers["api-key"] == "k" and "authorization" not in req.headers
    assert req.url.params["api-version"] == "2025-01-01"
    assert "max_tokens" in json.loads(req.content)


def test_provider_config_errors():
    with pytest.raises(LLMError, match="api_key"):
        AnthropicProvider("c", LLMProviderConfig(type="anthropic"))
    with pytest.raises(LLMError, match="model"):
        OpenAIProvider("o", LLMProviderConfig(type="openai", api_key="k"))


def test_a_reply_cut_off_at_the_token_limit_fails_clearly(respx_mock):
    respx_mock.post("https://llm.example/v1/chat/completions").respond(
        json={
            "choices": [
                {"message": {"content": None, "reasoning": "thinking..."}, "finish_reason": "length"}
            ],
            "usage": {"completion_tokens": 4096, "completion_tokens_details": {"reasoning_tokens": 4095}},
        }
    )
    provider = OpenAICompatibleProvider(
        "local", LLMProviderConfig(type="openai_compatible", model="m", base_url="https://llm.example/v1")
    )
    with pytest.raises(ReplyCutOff, match=r"cut off at the limit of 4096 tokens, 4095 of them on reasoning"):
        provider.complete(system="s", messages=[LLMMessage("user", "u")])
    assert provider.check() == []  # a reasoning model thinks past the check's 16 tokens: it still answered

    respx_mock.post("https://api.anthropic.com/v1/messages").respond(
        json={"content": [{"type": "text", "text": '{"actions": ['}], "stop_reason": "max_tokens"}
    )
    claude = AnthropicProvider("c", LLMProviderConfig(type="anthropic", api_key="sk", max_tokens=100))
    with pytest.raises(ReplyCutOff, match="cut off at the limit of 100 tokens"):
        claude.complete(system="s", messages=[LLMMessage("user", "hi")])
    assert claude.check() == []


def test_an_empty_reply_names_the_reason(respx_mock):
    respx_mock.post("https://llm.example/v1/chat/completions").respond(
        json={"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]}
    )
    provider = OpenAICompatibleProvider(
        "local", LLMProviderConfig(type="openai_compatible", model="m", base_url="https://llm.example/v1")
    )
    with pytest.raises(LLMError, match=r"empty reply \(finish_reason=content_filter\)"):
        provider.complete(system="s", messages=[LLMMessage("user", "u")])
