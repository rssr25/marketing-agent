"""Social networks."""

from __future__ import annotations

import mimetypes

import httpx

from marketing_agent.errors import PermanentAdapterError
from marketing_agent.http import request

MAX_MEDIA_BYTES = 15 * 1024 * 1024


def download_media(client: httpx.Client, url: str) -> tuple[bytes, str, str]:
    """Fetch a media file from the asset library. Returns (bytes, mime type, file name)."""
    response = request(client, "GET", url, service="media download")
    data = response.content
    if len(data) > MAX_MEDIA_BYTES:
        raise PermanentAdapterError(f"media file {url} is larger than {MAX_MEDIA_BYTES // (1024 * 1024)} MB")
    mime = response.headers.get("content-type", "").split(";")[0].strip()
    if not mime or mime == "application/octet-stream":
        mime = mimetypes.guess_type(url)[0] or "application/octet-stream"
    name = url.rsplit("/", 1)[-1].split("?", 1)[0] or "upload"
    return data, mime, name
