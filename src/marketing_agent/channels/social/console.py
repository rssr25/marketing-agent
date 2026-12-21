"""Dry-run social channel: writes each post to ``<data_dir>/outbox`` instead of publishing."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from marketing_agent.channels.base import SocialChannel, network_name
from marketing_agent.models import PublishResult
from marketing_agent.rendering import SocialPost


class ConsoleSocialSettings(BaseModel):
    max_length: int | None = None
    network: str = "generic"


class ConsoleSocialChannel(SocialChannel):
    Settings = ConsoleSocialSettings
    settings: ConsoleSocialSettings
    default_max_length = 3000

    @classmethod
    def network_of(cls, settings: Mapping[str, Any]) -> str | None:
        return network_name(settings.get("network"))

    def publish(self, post: SocialPost, *, item_id: str) -> PublishResult:
        outbox = self.ctx.data_dir / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"{self.name}-{item_id}.json"
        path.write_text(
            json.dumps(
                {
                    "channel": self.name,
                    "network": self.settings.network,
                    "language": post.language,
                    "text": post.text,
                    "media": [m.model_dump(mode="json") for m in post.media],
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return PublishResult(external_id=item_id, url=f"file://{path}", details={"path": str(path)})
