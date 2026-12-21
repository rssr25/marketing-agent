"""Generic webhook: POST each approved post as JSON to any URL (Zapier, Make, n8n, Buffer via a bridge, your
own service). The body is signed with HMAC-SHA256 in ``X-Marketing-Agent-Signature`` when a secret is set."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

from marketing_agent.channels.base import SocialChannel, network_name
from marketing_agent.http import json_or_empty, make_client, request
from marketing_agent.models import PublishResult
from marketing_agent.rendering import SocialPost


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


class WebhookSocialSettings(BaseModel):
    url: str
    secret: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    network: str | None = Field(
        default=None, description="The network the receiving service posts to, e.g. instagram (sets checks)"
    )
    max_length: int | None = None
    timeout_seconds: float = 30.0


class WebhookSocialChannel(SocialChannel):
    Settings = WebhookSocialSettings
    settings: WebhookSocialSettings
    default_max_length = 3000

    @classmethod
    def network_of(cls, settings: Mapping[str, Any]) -> str | None:
        return network_name(settings.get("network"))

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._client = make_client(timeout=self.settings.timeout_seconds, headers=self.settings.headers)

    def publish(self, post: SocialPost, *, item_id: str) -> PublishResult:
        payload = {
            "event": "social_post.publish",
            "channel": self.name,
            "item_id": item_id,
            "language": post.language,
            "text": post.text,
            "media": [m.model_dump(mode="json") for m in post.media],
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Idempotency-Key": item_id}
        if self.settings.secret:
            headers["X-Marketing-Agent-Signature"] = sign(self.settings.secret, body)
        response = request(
            self._client, "POST", self.settings.url, content=body, headers=headers, service="webhook"
        )
        data = json_or_empty(response)
        ext = data.get("id") if isinstance(data, dict) else None
        url = data.get("url") if isinstance(data, dict) else None
        return PublishResult(external_id=str(ext) if ext else None, url=url)

    def close(self) -> None:
        self._client.close()
