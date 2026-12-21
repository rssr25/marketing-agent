"""Mastodon (and compatible servers). Needs an access token with ``write:statuses`` and ``write:media``."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from marketing_agent.channels.base import SocialChannel
from marketing_agent.channels.social import download_media
from marketing_agent.http import make_client, request
from marketing_agent.models import PublishResult
from marketing_agent.rendering import SocialPost


class MastodonSettings(BaseModel):
    base_url: str
    access_token: str
    visibility: str = Field(default="public", pattern="^(public|unlisted|private|direct)$")
    max_length: int | None = None
    timeout_seconds: float = 60.0


class MastodonChannel(SocialChannel):
    Settings = MastodonSettings
    settings: MastodonSettings
    default_max_length = 500
    network = "mastodon"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._base = self.settings.base_url.rstrip("/")
        self._client = make_client(
            timeout=self.settings.timeout_seconds,
            headers={"Authorization": f"Bearer {self.settings.access_token}"},
        )
        self._media_client = make_client(timeout=self.settings.timeout_seconds)

    def publish(self, post: SocialPost, *, item_id: str) -> PublishResult:
        media_ids = []
        for media in post.media[:4]:
            data, mime, name = download_media(self._media_client, media.url)
            uploaded = request(
                self._client,
                "POST",
                f"{self._base}/api/v2/media",
                files={"file": (name, data, mime)},
                data={"description": media.alt} if media.alt else None,
                service="mastodon",
            ).json()
            media_ids.append(uploaded["id"])
        body: dict[str, Any] = {
            "status": post.text,
            "visibility": self.settings.visibility,
            "language": post.language,
        }
        if media_ids:
            body["media_ids"] = media_ids
        status = request(
            self._client,
            "POST",
            f"{self._base}/api/v1/statuses",
            json=body,
            headers={"Idempotency-Key": item_id},
            service="mastodon",
        ).json()
        return PublishResult(external_id=str(status.get("id")), url=status.get("url"))

    def check(self) -> list[str]:
        try:
            request(
                self._client, "GET", f"{self._base}/api/v1/accounts/verify_credentials", service="mastodon"
            )
        except Exception as exc:
            return [str(exc)]
        return []

    def close(self) -> None:
        self._client.close()
        self._media_client.close()
