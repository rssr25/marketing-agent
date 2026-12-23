"""Pictures: what mail programs and networks take, whether an address really opens one, and the library
(knowledge/assets.yaml), to which a picture that a person adds on the dashboard belongs from then on."""

from __future__ import annotations

import textwrap
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import httpx
import yaml
from sqlalchemy import select

from marketing_agent.channels.base import NETWORKS, channel_network
from marketing_agent.clock import to_local
from marketing_agent.db import ItemRow
from marketing_agent.errors import ConfigError
from marketing_agent.http import USER_AGENT
from marketing_agent.knowledge import Asset, assets_in
from marketing_agent.models import ActionKind, ItemStatus
from marketing_agent.repository import content_of
from marketing_agent.text import slug

if TYPE_CHECKING:
    from marketing_agent.app import App
    from marketing_agent.config import AppConfig

NEW_LIBRARY = """\
# Pictures your team may use. The address has to open the picture itself, for anyone. alt says what it
# shows, for people who cannot see it. channels limits a picture to some channels; leave it out to allow all.
"""
REST_DAYS = 14  # until the team shows a picture again to the same people
FIRST_BYTES = 512 * 1024  # a JPEG says its size behind its metadata, which can hold a preview picture
MB = 1_000_000


@dataclass(frozen=True)
class Limits:
    """What a place takes. Empty and 0 mean that no limit is known."""

    place: str = ""
    kinds: tuple[str, ...] = ()
    size: int = 0  # bytes
    shape: tuple[str, str] | None = None  # width to height, from the most upright to the widest
    takes: str = "takes"


MAILS = Limits("many mail programs", kinds=("png", "jpeg", "gif"), takes="show")
# Instagram: https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media
# LinkedIn: https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/images-api
# Bluesky: the lexicon app.bsky.embed.images
NETWORK_LIMITS = {
    "instagram": Limits("Instagram", kinds=("jpeg",), size=8 * 1024 * 1024, shape=("4:5", "1.91:1")),
    "linkedin": Limits("LinkedIn", kinds=("jpeg", "png", "gif")),
    "bluesky": Limits("Bluesky", size=2_000_000),
}
_ENDINGS = {"jpg": "jpeg", "tif": "tiff", "svgz": "svg"}
_KINDS = frozenset({"jpeg", "png", "gif", "webp", "avif", "svg", "ico", "heic", "bmp", "tiff"})
_TYPES = {"svg+xml": "svg", "x-icon": "ico", "vnd.microsoft.icon": "ico", "jpg": "jpeg", "pjpeg": "jpeg"}
_SIGNATURES = {b"\xff\xd8\xff": "jpeg", b"\x89PNG": "png", b"GIF8": "gif"}
_NAMES = {"jpeg": "JPG", "webp": "WebP", "tiff": "TIFF"}  # the others are written in capitals


@dataclass(frozen=True)
class PictureFile:
    """A picture as its address serves it. An empty ``kind`` and a 0 mean that nothing says so."""

    kind: str = ""
    size: int = 0
    width: int = 0
    height: int = 0


class NoPicture(ConfigError):
    """The address does not open a picture."""


def kind_of(address: str) -> str:
    """The kind of picture an address names by its ending; empty when it names none."""
    ending = PurePosixPath(urlsplit(address).path).suffix.lower().lstrip(".")
    kind = _ENDINGS.get(ending, ending)
    return kind if kind in _KINDS else ""


def look_at(address: str) -> PictureFile:
    """Open the address like the servers of the networks and mail programs do, and see what comes. Raises
    :class:`NoPicture`, or httpx's own error when nothing answers."""
    if not address.startswith("https://"):
        raise NoPicture("The address of a picture has to start with https://")
    try:
        httpx.URL(address)
    except httpx.InvalidURL as exc:
        raise NoPicture(f"This is not an address: {address}") from exc
    headers = {"User-Agent": USER_AGENT}
    start = b""
    with httpx.stream("GET", address, timeout=10, follow_redirects=True, headers=headers) as response:
        if response.status_code >= 400:
            raise NoPicture(f"This picture does not open (HTTP {response.status_code}): {address}")
        served, size = response.headers.get("content-type", ""), response.headers.get("content-length", "")
        for chunk in response.iter_bytes():
            start += chunk
            if len(start) >= FIRST_BYTES:
                break
        else:
            size = str(len(start))
    kind = next((kind for mark, kind in _SIGNATURES.items() if start.startswith(mark)), "")
    if not kind:
        family, _, name = served.lower().split(";")[0].strip().partition("/")
        if family != "image":
            raise NoPicture(
                f"This address opens a page, not a picture: {address} Right-click the picture on that page, "
                "choose “Copy image address” and use that."
            )
        kind = _TYPES.get(name, name)
    width, height = _jpeg_size(start) if kind == "jpeg" else (0, 0)
    return PictureFile(kind, int(size) if size.isdigit() else 0, width, height)


def _jpeg_size(data: bytes) -> tuple[int, int]:
    """Width and height from a JPEG's header, or zeros when they do not stand in ``data``."""
    at = 2
    while at + 9 <= len(data) and data[at] == 0xFF:
        marker = data[at + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):  # those hold tables, not the frame
            return int.from_bytes(data[at + 7 : at + 9]), int.from_bytes(data[at + 5 : at + 7])
        at += 2 + int.from_bytes(data[at + 2 : at + 4])
    return 0, 0


def limits_for(cfg: AppConfig, kind: str, channel: str) -> Limits:
    if kind == ActionKind.EMAIL_CAMPAIGN.value:
        return MAILS
    conf = cfg.channels.get(channel)
    network = channel_network(cfg, channel) if conf else None
    limits = NETWORK_LIMITS.get(network or "", Limits(NETWORKS.get(network or "", channel)))
    stories = conf is not None and conf.settings.get("media_type") == "STORIES"  # upright, unlike the feed
    return replace(limits, shape=None) if stories else limits


def refusal(picture: PictureFile, limits: Limits) -> str | None:
    """Why a place does not take this picture, or None if it does as far as we can tell."""
    if limits.kinds and picture.kind and picture.kind not in limits.kinds:
        name, *others, last = (_NAMES.get(kind, kind.upper()) for kind in (picture.kind, *limits.kinds))
        choice = f"{', '.join(others)} or {last}" if others else last
        return f"{limits.place} {limits.takes} no {name} pictures. Save it as {choice}"
    if limits.size and picture.size > limits.size:
        return (
            f"the picture has {picture.size / MB:.1f} MB, and {limits.place} takes at most "
            f"{limits.size // MB}. Save it smaller"
        )
    if limits.shape and picture.height:
        upright, wide = (float(w) / float(h) for w, h in (side.split(":") for side in limits.shape))
        shape = picture.width / picture.height
        if not upright - 0.01 <= shape <= wide + 0.01:
            tall = shape < upright
            return (
                f"the picture is too {'tall' if tall else 'wide'} for {limits.place}, at {picture.width} by "
                f"{picture.height}. Cut it to {limits.shape[0 if tall else 1]}"
            )
    return None


def library_for(app: App, kind: str, channel: str) -> list[Asset]:
    """The pictures of the library that a message of this kind could show there."""
    limits = limits_for(app.cfg, kind, channel)
    fits = (a for a in app.kb.assets if not a.channels or channel in a.channels)
    return [a for a in fits if refusal(PictureFile(kind_of(a.url)), limits) is None]


def _shown(app: App, channel: str, language: str, *, but: str = "") -> dict[str, list[date]]:
    """When people saw each picture on a channel lately, or will see it: what waits for an OK counts too.
    ``but`` is the message that looks for a picture."""
    days: dict[str, list[date]] = {}
    with app.db.session() as session:
        rows = session.scalars(
            select(ItemRow).where(
                ItemRow.channel == channel,
                ItemRow.language == language,
                ItemRow.id != but,
                ItemRow.scheduled_for > app.clock.now() - timedelta(days=REST_DAYS),
                ItemRow.status.not_in([ItemStatus.REJECTED.value, ItemStatus.CANCELLED.value]),
                ItemRow.content.is_not(None),
            )
        )
        for row in rows:
            content = content_of(row)
            for picture in content.media if content else []:
                if picture.asset_id:
                    days.setdefault(picture.asset_id, []).append(to_local(row.scheduled_for, app.tz).date())
    return days


def offered(app: App, item: ItemRow) -> list[Asset]:
    """The pictures the team may choose from for a message: none that the same people see less than
    ``REST_DAYS`` days before or after it. A person may take any of the library."""
    day = to_local(item.scheduled_for, app.tz).date()
    shown = _shown(app, item.channel, item.language, but=item.id)
    return [
        asset
        for asset in library_for(app, item.kind, item.channel)
        if all(abs((day - other).days) >= REST_DAYS for other in shown.get(asset.id, []))
    ]


def free_from(app: App, channel: str, language: str) -> dict[str, date]:
    """From which day on the team may show each picture on a channel again; those shown lately only."""
    return {
        asset_id: max(days) + timedelta(days=REST_DAYS)
        for asset_id, days in _shown(app, channel, language).items()
    }


def problem_with(address: str, limits: Limits) -> str | None:
    """Why the picture at this address cannot be used there, or None: it opens, and the place takes it."""
    try:
        return refusal(look_at(address), limits)
    except NoPicture as exc:
        return str(exc)
    except httpx.HTTPError as exc:
        return f"could not open {address} ({exc.__class__.__name__})"


def add_picture(root: Path, url: str, alt: str, language: str, *, ai_generated: bool = False) -> str:
    """Add a picture to assets.yaml below what stands there, comments and all. Returns its id."""
    path = root / "assets.yaml"
    text = path.read_text(encoding="utf-8") if path.exists() else NEW_LIBRARY
    known = assets_in(text, path)
    for asset in known:
        if asset.url == url:
            return asset.id
    taken = {asset.id for asset in known}
    name = slug(PurePosixPath(unquote(urlsplit(url).path)).stem, sep="-", max_len=40, fallback="picture")
    asset_id = next(i for i in (name, *(f"{name}-{n}" for n in range(2, len(taken) + 3))) if i not in taken)
    entry: dict[str, Any] = {"id": asset_id, "url": url, "alt": {language: alt}}
    if ai_generated:
        entry["ai_generated"] = True
    lines = yaml.safe_dump([entry], sort_keys=False, allow_unicode=True, width=10_000)
    head = text.rstrip().removesuffix("[]").rstrip()  # an empty list
    for indent in ("", "  "):  # a plain list, or one under "assets:"
        new = f"{head}\n{textwrap.indent(lines, indent)}"
        try:
            found = assets_in(new, path)
        except ConfigError:
            continue
        if [a.id for a in found] == [*(a.id for a in known), asset_id]:
            path.write_text(new, encoding="utf-8")
            return asset_id
    raise ConfigError(f"could not add the picture to {path.name}. Add it there by hand:\n{lines}")
