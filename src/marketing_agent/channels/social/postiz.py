"""Postiz (https://postiz.com): one API for 30+ networks, self-hosted or cloud.

Configure one channel per Postiz integration (a connected LinkedIn page, Instagram account, ...).
Cloud base URL: ``https://api.postiz.com/public/v1``; self-hosted: ``https://<your-domain>/api/public/v1``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, Field

from marketing_agent.channels.base import SocialChannel, network_name
from marketing_agent.channels.social import download_media
from marketing_agent.errors import PermanentAdapterError
from marketing_agent.http import make_client, request
from marketing_agent.models import PublishResult
from marketing_agent.rendering import SocialPost


class PostizSettings(BaseModel):
    api_key: str
    integration_id: str
    provider: str = Field(
        description="Postiz provider type used as settings.__type, e.g. linkedin, instagram, x"
    )
    base_url: str = "https://api.postiz.com/public/v1"
    provider_settings: dict[str, Any] = Field(default_factory=dict)
    short_link: bool = False
    max_length: int | None = None
    timeout_seconds: float = 60.0


class PostizChannel(SocialChannel):
    Settings = PostizSettings
    settings: PostizSettings
    default_max_length = 3000

    @classmethod
    def network_of(cls, settings: Mapping[str, Any]) -> str | None:
        return network_name(settings.get("provider"))

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        s = self.settings
        self._base = s.base_url.rstrip("/")
        self._client = make_client(timeout=s.timeout_seconds, headers={"Authorization": s.api_key})
        self._media_client = make_client(timeout=s.timeout_seconds)

    def _upload(self, url: str) -> dict[str, str]:
        data, mime, name = download_media(self._media_client, url)
        uploaded = request(
            self._client,
            "POST",
            f"{self._base}/upload",
            files={"file": (name, data, mime)},
            service="postiz",
        ).json()
        if not uploaded.get("path"):
            raise PermanentAdapterError(f"postiz: upload returned no path: {uploaded!r}")
        return {"id": str(uploaded.get("id", "")), "path": uploaded["path"]}

    def publish(self, post: SocialPost, *, item_id: str) -> PublishResult:
        images = []
        for media in post.media:
            uploaded = self._upload(media.url)
            if media.alt:
                uploaded["alt"] = media.alt
            images.append(uploaded)
        body = {
            "type": "now",
            "date": self.ctx.clock.now().isoformat().replace("+00:00", "Z"),
            "shortLink": self.settings.short_link,
            "tags": [],
            "posts": [
                {
                    "integration": {"id": self.settings.integration_id},
                    "value": [{"content": post.text, "image": images}],
                    "settings": {"__type": self.settings.provider, **self.settings.provider_settings},
                }
            ],
        }
        result = request(
            self._client, "POST", f"{self._base}/posts", json=body, retries=0, service="postiz"
        ).json()
        first = result[0] if isinstance(result, list) and result else {}
        return PublishResult(external_id=str(first.get("postId") or "") or None, details={"response": result})

    def check(self) -> list[str]:
        try:
            integrations = request(self._client, "GET", f"{self._base}/integrations", service="postiz").json()
        except Exception as exc:
            return [str(exc)]
        match = next((i for i in integrations if str(i.get("id")) == self.settings.integration_id), None)
        if match is None:
            return [f"postiz integration {self.settings.integration_id} not found"]
        if match.get("disabled"):
            return [f"postiz integration {self.settings.integration_id} is disabled"]
        return []

    def close(self) -> None:
        self._client.close()
        self._media_client.close()
