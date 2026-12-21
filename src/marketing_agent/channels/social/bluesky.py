"""Bluesky via the AT Protocol. Use an app password, never the account password.

Links and hashtags are turned into rich-text facets (byte ranges in UTF-8) so they are clickable.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel

from marketing_agent.channels.base import SocialChannel
from marketing_agent.channels.social import download_media
from marketing_agent.errors import PermanentAdapterError
from marketing_agent.http import make_client, request
from marketing_agent.models import PublishResult
from marketing_agent.rendering import SocialPost
from marketing_agent.utm import URL_RE

_TAG = re.compile(r"(?<![\w#])#([^\s#.,;:!?()\[\]{}]+)", re.UNICODE)


def build_facets(text: str) -> list[dict[str, Any]]:
    facets: list[dict[str, Any]] = []

    def byte_span(start: int, end: int) -> dict[str, int]:
        return {"byteStart": len(text[:start].encode("utf-8")), "byteEnd": len(text[:end].encode("utf-8"))}

    for match in URL_RE.finditer(text):
        url = match.group(0).rstrip(".,;:!?")
        facets.append(
            {
                "index": byte_span(match.start(), match.start() + len(url)),
                "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}],
            }
        )
    for match in _TAG.finditer(text):
        facets.append(
            {
                "index": byte_span(match.start(), match.end()),
                "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": match.group(1)}],
            }
        )
    return facets


class BlueskySettings(BaseModel):
    identifier: str
    app_password: str
    service: str = "https://bsky.social"
    max_length: int | None = None
    timeout_seconds: float = 60.0


class BlueskyChannel(SocialChannel):
    Settings = BlueskySettings
    settings: BlueskySettings
    default_max_length = 300
    network = "bluesky"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._base = self.settings.service.rstrip("/")
        self._client = make_client(timeout=self.settings.timeout_seconds)

    def _session(self) -> tuple[str, str]:
        data = request(
            self._client,
            "POST",
            f"{self._base}/xrpc/com.atproto.server.createSession",
            json={"identifier": self.settings.identifier, "password": self.settings.app_password},
            service="bluesky",
        ).json()
        return data["accessJwt"], data["did"]

    def publish(self, post: SocialPost, *, item_id: str) -> PublishResult:
        if len(post.text) > self.max_length:
            raise PermanentAdapterError(f"bluesky posts are limited to {self.max_length} characters")
        token, did = self._session()
        auth = {"Authorization": f"Bearer {token}"}
        record: dict[str, Any] = {
            "$type": "app.bsky.feed.post",
            "text": post.text,
            "createdAt": self.ctx.clock.now().isoformat().replace("+00:00", "Z"),
            "langs": [post.language],
        }
        facets = build_facets(post.text)
        if facets:
            record["facets"] = facets
        if post.media:
            images = []
            for media in post.media[:4]:
                data, mime, _ = download_media(self._client, media.url)
                blob = request(
                    self._client,
                    "POST",
                    f"{self._base}/xrpc/com.atproto.repo.uploadBlob",
                    content=data,
                    headers={**auth, "Content-Type": mime},
                    service="bluesky",
                ).json()["blob"]
                images.append({"alt": media.alt, "image": blob})
            record["embed"] = {"$type": "app.bsky.embed.images", "images": images}
        created = request(
            self._client,
            "POST",
            f"{self._base}/xrpc/com.atproto.repo.createRecord",
            json={"repo": did, "collection": "app.bsky.feed.post", "record": record},
            headers=auth,
            retries=0,
            service="bluesky",
        ).json()
        uri = created.get("uri", "")
        rkey = uri.rsplit("/", 1)[-1] if uri else ""
        url = f"https://bsky.app/profile/{self.settings.identifier}/post/{rkey}" if rkey else None
        return PublishResult(external_id=uri or None, url=url)

    def check(self) -> list[str]:
        try:
            self._session()
        except Exception as exc:
            return [str(exc)]
        return []

    def close(self) -> None:
        self._client.close()
