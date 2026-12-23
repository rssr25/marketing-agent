"""Channel interfaces. A channel is a configured connection to one email provider, one social account, or the
product itself (which receives approved retention message templates and sends them).

To add a provider, subclass :class:`EmailChannel`, :class:`SocialChannel` or :class:`ProductChannel`, define a
``Settings`` model, and register it in ``registry.BUILTINS`` or through the ``marketing_agent.adapters``
entry-point group.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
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


# Networks as people write them.
NETWORKS = {
    "linkedin": "LinkedIn",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "mastodon": "Mastodon",
    "bluesky": "Bluesky",
    "threads": "Threads",
    "x": "X",
    "twitter": "X",
    "youtube": "YouTube",
    "tiktok": "TikTok",
    "pinterest": "Pinterest",
    "github": "GitHub",
    "reddit": "Reddit",
    "hacker-news": "Hacker News",
    "whatsapp": "WhatsApp",
}
# Length limits per network, for adapters that can post to several (Postiz, the console, a webhook bridge).
NETWORK_MAX_LENGTH: dict[str, int] = {
    "instagram": 2200,
    "linkedin": 3000,
    "facebook": 5000,
    "mastodon": 500,
    "bluesky": 300,
    "threads": 500,
    "x": 280,
    "twitter": 280,
}
# Networks that take no post without an image.
NETWORKS_NEEDING_MEDIA = frozenset({"instagram"})
# Networks where nobody can tap a link in a post: the way to the page is the link in the profile.
NETWORKS_WITHOUT_LINKS = frozenset({"instagram", "tiktok"})


def network_name(value: Any) -> str | None:
    """A network as the rest of the code names it: ``Instagram`` and Postiz's ``instagram-standalone`` are
    both ``instagram``. None when no network is named."""
    name = str(value or "").strip().lower().split("-")[0]
    return None if name in ("", "generic") else name


class SocialChannel(Channel):
    kind = "social"
    default_max_length: ClassVar[int] = 3000
    network: ClassVar[str | None] = None  # set by adapters that always post to the same network

    @classmethod
    def network_of(cls, settings: Mapping[str, Any]) -> str | None:
        """The network a channel with these settings posts to. Reads the settings only: no credentials."""
        return cls.network

    @classmethod
    def max_length_of(cls, settings: Mapping[str, Any]) -> int:
        value = settings.get("max_length")
        if value:
            return int(value)
        if cls.network is None:
            return NETWORK_MAX_LENGTH.get(cls.network_of(settings) or "", cls.default_max_length)
        return cls.default_max_length

    @property
    def max_length(self) -> int:
        return self.max_length_of(self.channel.settings)

    @abstractmethod
    def publish(self, post: SocialPost, *, item_id: str) -> PublishResult: ...


class ProductChannel(Channel):
    """Hands approved retention message templates to the product, which fills them in and sends them to the
    people who qualify. The payload is the same for every adapter (``retention.hand_off_payload``)."""

    kind = "product"

    @abstractmethod
    def hand_off(self, payload: dict[str, Any], *, item_id: str) -> PublishResult:
        """Deliver one approved template. A newer version of the same ``payload['template']`` replaces the
        older one in the product."""


_CHANNEL_CLASSES: dict[str, type[Channel]] = {
    "email": EmailChannel,
    "social": SocialChannel,
    "product": ProductChannel,
}


def build_channel(cfg: AppConfig, name: str, ctx: AdapterContext) -> Channel:
    from marketing_agent.errors import ConfigError
    from marketing_agent.registry import adapter_class, parse_settings

    conf = cfg.channels.get(name)
    if conf is None:
        raise ConfigError(f"unknown channel {name!r}")
    if not conf.enabled:
        raise ConfigError(f"channel {name!r} is disabled")
    cls = adapter_class(conf.kind, conf.type)
    expected = _CHANNEL_CLASSES[conf.kind]
    if not issubclass(cls, expected):
        raise ConfigError(f"{conf.type} is not a {conf.kind} adapter")
    settings = parse_settings(cls, conf.settings, f"channels.{name}.settings")
    return cls(name, settings, conf, ctx)


def _social_class(cfg: AppConfig, name: str) -> type[SocialChannel] | None:
    from marketing_agent.registry import adapter_class

    conf = cfg.channels[name]
    if conf.kind != "social":
        return None
    cls = adapter_class("social", conf.type)
    return cls if isinstance(cls, type) and issubclass(cls, SocialChannel) else None


def channel_max_length(cfg: AppConfig, name: str) -> int | None:
    """Social length limit without instantiating the adapter (no credentials touched)."""
    cls = _social_class(cfg, name)
    return cls.max_length_of(cfg.channels[name].settings) if cls else None


def channel_network(cfg: AppConfig, name: str) -> str | None:
    """The network a social channel posts to, whichever adapter carries it (no credentials touched)."""
    cls = _social_class(cfg, name)
    return cls.network_of(cfg.channels[name].settings) if cls else None


def channel_needs_media(cfg: AppConfig, name: str) -> bool:
    return channel_network(cfg, name) in NETWORKS_NEEDING_MEDIA


def channel_takes_links(cfg: AppConfig, name: str) -> bool:
    return channel_network(cfg, name) not in NETWORKS_WITHOUT_LINKS
