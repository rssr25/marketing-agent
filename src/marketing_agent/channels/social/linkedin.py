"""LinkedIn Posts API (organization pages or members), through LinkedIn's official, versioned REST API.

Needs an OAuth access token with ``w_organization_social`` (pages) or ``w_member_social`` (members). LinkedIn
retires API versions about a year after release; keep ``version`` (YYYYMM) current.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel

from marketing_agent.channels.base import SocialChannel
from marketing_agent.channels.social import download_media
from marketing_agent.errors import PermanentAdapterError
from marketing_agent.http import make_client, request
from marketing_agent.models import PublishResult
from marketing_agent.rendering import SocialPost

_RESERVED = re.compile(r"([\\|{}@\[\]()<>#*_~])")
_HASHTAG = re.compile(r"(?<![\w#])#(\w+)", re.UNICODE)


def to_little_text(text: str) -> str:
    """LinkedIn's ``commentary`` uses "little text": reserved characters must be escaped, and hashtags use
    ``{hashtag|\\#|tag}`` so they stay clickable."""
    tags: list[str] = []

    def _tag(match: re.Match[str]) -> str:
        tags.append(match.group(1))
        return f"\x00{len(tags) - 1}\x00"

    protected = _HASHTAG.sub(_tag, text)
    escaped = _RESERVED.sub(r"\\\1", protected)
    return re.sub(r"\x00(\d+)\x00", lambda m: "{hashtag|\\#|" + tags[int(m.group(1))] + "}", escaped)


class LinkedInSettings(BaseModel):
    access_token: str
    author_urn: str
    version: str = "202609"
    max_length: int | None = None
    timeout_seconds: float = 60.0


class LinkedInChannel(SocialChannel):
    Settings = LinkedInSettings
    settings: LinkedInSettings
    default_max_length = 3000
    network = "linkedin"
    base = "https://api.linkedin.com/rest"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        s = self.settings
        if not re.fullmatch(r"urn:li:(organization|person):\w+", s.author_urn):
            raise PermanentAdapterError("linkedin author_urn must look like urn:li:organization:12345")
        self._client = make_client(
            timeout=s.timeout_seconds,
            headers={
                "Authorization": f"Bearer {s.access_token}",
                "LinkedIn-Version": s.version,
                "X-Restli-Protocol-Version": "2.0.0",
            },
        )
        self._upload_client = make_client(timeout=s.timeout_seconds)

    def _upload_image(self, url: str) -> str:
        data, mime, _ = download_media(self._upload_client, url)
        init = request(
            self._client,
            "POST",
            f"{self.base}/images",
            params={"action": "initializeUpload"},
            json={"initializeUploadRequest": {"owner": self.settings.author_urn}},
            service="linkedin",
        ).json()
        value = init.get("value") or {}
        upload_url, image_urn = value.get("uploadUrl"), value.get("image")
        if not upload_url or not image_urn:
            raise PermanentAdapterError(f"linkedin: unexpected initializeUpload response {init!r}")
        request(
            self._upload_client,
            "PUT",
            upload_url,
            content=data,
            headers={"Authorization": f"Bearer {self.settings.access_token}", "Content-Type": mime},
            service="linkedin upload",
        )
        return str(image_urn)

    def publish(self, post: SocialPost, *, item_id: str) -> PublishResult:
        body: dict[str, Any] = {
            "author": self.settings.author_urn,
            "commentary": to_little_text(post.text),
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        if post.media:
            images = [{"id": self._upload_image(m.url), "altText": m.alt[:4086]} for m in post.media[:20]]
            if len(images) == 1:
                body["content"] = {"media": images[0]}
            else:
                body["content"] = {"multiImage": {"images": images}}
        response = request(
            self._client, "POST", f"{self.base}/posts", json=body, retries=0, service="linkedin"
        )
        urn = response.headers.get("x-restli-id") or response.headers.get("x-linkedin-id")
        url = f"https://www.linkedin.com/feed/update/{quote(urn, safe=':')}/" if urn else None
        return PublishResult(external_id=urn, url=url)

    def close(self) -> None:
        self._client.close()
        self._upload_client.close()
