"""Adapter registry.

Built-in adapters are referenced by import path so that unused providers are never imported. Third-party
packages can add adapters through the ``marketing_agent.adapters`` entry-point group, using names like
``email.postmark`` or ``social.threads`` that point at an adapter class::

    [project.entry-points."marketing_agent.adapters"]
    "email.postmark" = "my_package.postmark:PostmarkChannel"

Every adapter class has a ``Settings`` pydantic model that validates its ``settings:`` block.
"""

from __future__ import annotations

import importlib
from importlib.metadata import entry_points
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from marketing_agent.config import format_validation_error
from marketing_agent.errors import ConfigError

AdapterKind = Literal["llm", "email", "social", "product", "notifier", "signals", "search"]

BUILTINS: dict[tuple[str, str], str] = {
    ("llm", "anthropic"): "marketing_agent.llm.anthropic:AnthropicProvider",
    ("llm", "claude_code"): "marketing_agent.llm.claude_code:ClaudeCodeProvider",
    ("llm", "openai"): "marketing_agent.llm.openai:OpenAIProvider",
    ("llm", "openai_compatible"): "marketing_agent.llm.openai:OpenAICompatibleProvider",
    ("llm", "openrouter"): "marketing_agent.llm.openai:OpenRouterProvider",
    ("llm", "fake"): "marketing_agent.llm.fake:FakeProvider",
    ("email", "smtp"): "marketing_agent.channels.email.smtp:SMTPChannel",
    ("email", "mailjet"): "marketing_agent.channels.email.mailjet:MailjetChannel",
    ("email", "sendgrid"): "marketing_agent.channels.email.sendgrid:SendGridChannel",
    ("email", "brevo"): "marketing_agent.channels.email.brevo:BrevoChannel",
    ("email", "mailchimp"): "marketing_agent.channels.email.mailchimp:MailchimpChannel",
    ("email", "console"): "marketing_agent.channels.email.console:ConsoleEmailChannel",
    ("social", "postiz"): "marketing_agent.channels.social.postiz:PostizChannel",
    ("social", "linkedin"): "marketing_agent.channels.social.linkedin:LinkedInChannel",
    ("social", "bluesky"): "marketing_agent.channels.social.bluesky:BlueskyChannel",
    ("social", "mastodon"): "marketing_agent.channels.social.mastodon:MastodonChannel",
    ("social", "instagram"): "marketing_agent.channels.social.instagram:InstagramChannel",
    ("social", "webhook"): "marketing_agent.channels.social.webhook:WebhookSocialChannel",
    ("social", "console"): "marketing_agent.channels.social.console:ConsoleSocialChannel",
    ("product", "webhook"): "marketing_agent.channels.product:WebhookProductChannel",
    ("product", "file"): "marketing_agent.channels.product:FileProductChannel",
    ("product", "console"): "marketing_agent.channels.product:ConsoleProductChannel",
    ("notifier", "slack"): "marketing_agent.notify.slack:SlackNotifier",
    ("notifier", "teams"): "marketing_agent.notify.teams:TeamsNotifier",
    ("notifier", "email"): "marketing_agent.notify.email:EmailNotifier",
    ("notifier", "webhook"): "marketing_agent.notify.webhook:WebhookNotifier",
    ("notifier", "console"): "marketing_agent.notify.console:ConsoleNotifier",
    ("signals", "csv"): "marketing_agent.signals.sources:CSVSource",
    ("signals", "http_json"): "marketing_agent.signals.sources:HTTPJSONSource",
    ("signals", "sql"): "marketing_agent.signals.sources:SQLSource",
    ("search", "brave"): "marketing_agent.search:BraveSearch",
    ("search", "tavily"): "marketing_agent.search:TavilySearch",
    ("search", "static"): "marketing_agent.search:StaticSearch",
}

ENTRY_POINT_GROUP = "marketing_agent.adapters"


def _load(path: str) -> type[Any]:
    module_name, _, attr = path.partition(":")
    module = importlib.import_module(module_name)
    cls = getattr(module, attr)
    if not isinstance(cls, type):
        raise ConfigError(f"{path} is not a class")
    return cls


def adapter_class(kind: AdapterKind, type_name: str) -> type[Any]:
    path = BUILTINS.get((kind, type_name))
    if path:
        return _load(path)
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        if ep.name == f"{kind}.{type_name}":
            cls = ep.load()
            if not isinstance(cls, type):
                raise ConfigError(f"entry point {ep.name} does not point at a class")
            return cls
    known = sorted({t for (k, t) in BUILTINS if k == kind} | set(_plugin_types(kind)))
    raise ConfigError(f"unknown {kind} adapter type {type_name!r}; available: {', '.join(known)}")


def _plugin_types(kind: str) -> list[str]:
    prefix = f"{kind}."
    return [
        ep.name[len(prefix) :] for ep in entry_points(group=ENTRY_POINT_GROUP) if ep.name.startswith(prefix)
    ]


def available(kind: AdapterKind) -> list[str]:
    return sorted({t for (k, t) in BUILTINS if k == kind} | set(_plugin_types(kind)))


def parse_settings(cls: type[Any], raw: dict[str, Any], where: str) -> BaseModel:
    model: type[BaseModel] | None = getattr(cls, "Settings", None)
    if model is None:
        raise ConfigError(f"adapter {cls.__name__} has no Settings model")
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"{where}: " + format_validation_error(exc)) from exc
