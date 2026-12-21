"""Instagram through Meta's Graph API (Instagram professional accounts).

Every post needs at least one image, hosted at a public URL (use the asset library). Stories can only be
published by Business accounts. Images marked ``ai_generated`` get Meta's AI label via ``is_ai_generated``.
"""

from __future__ import annotations

import time
from typing import Any

from pydantic import BaseModel, Field

from marketing_agent.channels.base import SocialChannel
from marketing_agent.errors import PermanentAdapterError, TransientAdapterError
from marketing_agent.http import make_client, request
from marketing_agent.models import MediaRef, PublishResult
from marketing_agent.rendering import SocialPost


class InstagramSettings(BaseModel):
    access_token: str
    ig_user_id: str
    graph_version: str = "v23.0"
    host: str = "https://graph.facebook.com"
    media_type: str = Field(default="FEED", pattern="^(FEED|STORIES)$")
    max_length: int | None = None
    timeout_seconds: float = 60.0
    container_wait_seconds: float = 60.0


class InstagramChannel(SocialChannel):
    Settings = InstagramSettings
    settings: InstagramSettings
    default_max_length = 2200
    network = "instagram"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        s = self.settings
        self._base = f"{s.host.rstrip('/')}/{s.graph_version}"
        self._client = make_client(timeout=s.timeout_seconds)

    def _post(self, path: str, params: dict[str, Any], *, retries: int = 2) -> dict[str, Any]:
        params = {**params, "access_token": self.settings.access_token}
        result: dict[str, Any] = request(
            self._client, "POST", f"{self._base}/{path}", data=params, retries=retries, service="instagram"
        ).json()
        return result

    def _container(self, media: MediaRef, *, caption: str | None, carousel_item: bool = False) -> str:
        params: dict[str, Any] = {"image_url": media.url}
        if self.settings.media_type == "STORIES":
            params["media_type"] = "STORIES"
        if carousel_item:
            params["is_carousel_item"] = "true"
        if caption is not None:
            params["caption"] = caption
        if media.alt and self.settings.media_type == "FEED":
            params["alt_text"] = media.alt
        if media.ai_generated:
            params["is_ai_generated"] = "true"
        return str(self._post(f"{self.settings.ig_user_id}/media", params)["id"])

    def _wait(self, container_id: str) -> None:
        deadline = time.monotonic() + self.settings.container_wait_seconds
        while True:
            status = request(
                self._client,
                "GET",
                f"{self._base}/{container_id}",
                params={"fields": "status_code", "access_token": self.settings.access_token},
                service="instagram",
            ).json()
            code = status.get("status_code")
            if code in (None, "FINISHED", "PUBLISHED"):
                return
            if code in ("ERROR", "EXPIRED"):
                raise PermanentAdapterError(f"instagram: media container {container_id} is {code}")
            if time.monotonic() > deadline:
                raise TransientAdapterError(f"instagram: media container {container_id} still {code}")
            time.sleep(2)

    def publish(self, post: SocialPost, *, item_id: str) -> PublishResult:
        if not post.media:
            raise PermanentAdapterError("instagram posts need at least one image from the asset library")
        stories = self.settings.media_type == "STORIES"
        caption = None if stories else post.text
        if stories or len(post.media) == 1:
            container = self._container(post.media[0], caption=caption)
        else:
            children = [self._container(m, caption=None, carousel_item=True) for m in post.media[:10]]
            for child in children:
                self._wait(child)
            container = str(
                self._post(
                    f"{self.settings.ig_user_id}/media",
                    {"media_type": "CAROUSEL", "children": ",".join(children), "caption": post.text},
                )["id"]
            )
        self._wait(container)
        published = self._post(
            f"{self.settings.ig_user_id}/media_publish", {"creation_id": container}, retries=0
        )
        return PublishResult(external_id=str(published.get("id")))

    def check(self) -> list[str]:
        try:
            request(
                self._client,
                "GET",
                f"{self._base}/{self.settings.ig_user_id}",
                params={"fields": "username", "access_token": self.settings.access_token},
                service="instagram",
            )
        except Exception as exc:
            return [str(exc)]
        return []

    def close(self) -> None:
        self._client.close()
