"""Channel interfaces. A channel is a configured connection to one email provider or social account.

To add a provider, subclass :class:`EmailChannel` or :class:`SocialChannel`, define a ``Settings`` model,
and register it in ``registry.BUILTINS`` or through the ``marketing_agent.adapters`` entry-point group.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel

from marketing_agent.clock import Clock
from marketing_agent.config import AppConfig, AudienceConfig, ChannelConfig
from marketing_agent.db import Database
from marketing_agent.models import EmailStats, PublishResult
from marketing_agent.rendering import RenderedEmail, SocialPost


@dataclass
class AdapterContext:
    cfg: AppConfig
    clock: Clock
    db: Database | None = None

    @property
    def data_dir(self) -> Path:
        return self.cfg.data_dir


class Channel(ABC):
    kind: ClassVar[str]
    Settings: ClassVar[type[BaseModel]]

    def __init__(self, name: str, settings: Any, channel: ChannelConfig, ctx: AdapterContext) -> None:
        self.name = name
        self.settings = settings
        self.channel = channel
        self.ctx = ctx

    def check(self) -> list[str]:
        """Cheap connectivity/credential check used by ``marketing-agent doctor --online``."""
        return []

    def close(self) -> None:  # noqa: B027 - optional hook
        pass


class EmailChannel(Channel):
    kind = "email"

    @abstractmethod
    def unsubscribe_placeholder(self, language: str) -> str:
        """The provider's merge tag that becomes a per-recipient unsubscribe link."""

    @abstractmethod
    def send_campaign(
        self,
        email: RenderedEmail,
        *,
        audience_key: str,
        audience: AudienceConfig,
        item_id: str,
    ) -> PublishResult:
        """Send ``email`` to every subscribed member of ``audience``."""

    @abstractmethod
    def send_test(self, email: RenderedEmail, recipients: list[str]) -> None:
        """Send a one-off test copy (subject prefixed with [TEST]) to ``recipients``."""

    def campaign_stats(self, external_id: str, *, item_id: str, sent_at: datetime) -> EmailStats | None:
        """Lifetime totals of a campaign this channel sent (``external_id`` is what ``send_campaign``
        returned), or None if this provider's statistics are not imported. Only the publisher calls it."""
        return None


class SocialChannel(Channel):
    kind = "social"
    default_max_length: ClassVar[int] = 3000

    @property
    def max_length(self) -> int:
        value = getattr(self.settings, "max_length", None)
        return int(value) if value else self.default_max_length

    @abstractmethod
    def publish(self, post: SocialPost, *, item_id: str) -> PublishResult: ...


def build_channel(cfg: AppConfig, name: str, ctx: AdapterContext) -> Channel:
    from marketing_agent.errors import ConfigError
    from marketing_agent.registry import adapter_class, parse_settings

    conf = cfg.channels.get(name)
    if conf is None:
        raise ConfigError(f"unknown channel {name!r}")
    if not conf.enabled:
        raise ConfigError(f"channel {name!r} is disabled")
    cls = adapter_class(conf.kind, conf.type)
    expected = EmailChannel if conf.kind == "email" else SocialChannel
    if not issubclass(cls, expected):
        raise ConfigError(f"{conf.type} is not a {conf.kind} adapter")
    settings = parse_settings(cls, conf.settings, f"channels.{name}.settings")
    return cls(name, settings, conf, ctx)


def channel_max_length(cfg: AppConfig, name: str) -> int | None:
    """Social length limit without instantiating the adapter (no credentials touched)."""
    from marketing_agent.registry import adapter_class

    conf = cfg.channels[name]
    if conf.kind != "social":
        return None
    cls = adapter_class("social", conf.type)
    override = conf.settings.get("max_length")
    return int(override) if override else int(getattr(cls, "default_max_length", 3000))
