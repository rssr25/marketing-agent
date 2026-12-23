"""Link handling: find URLs in text and tag your own links with UTM parameters, so the Analyst can tell which
channel and campaign brought each result."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from marketing_agent import text

if TYPE_CHECKING:
    from marketing_agent.config import AppConfig

URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'`]+", re.IGNORECASE)
_TRAILING = ".,;:!?*_"


def find_urls(text: str) -> list[str]:
    return [m.rstrip(_TRAILING) for m in URL_RE.findall(text or "")]


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def domain_matches(host: str, domains: list[str]) -> bool:
    host = host.lower()
    return any(host == d or host.endswith("." + d) for d in (d.lower().lstrip(".") for d in domains))


def strip_utm(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not k.startswith("utm_")]
    return urlunsplit(parts._replace(query=urlencode(query)))


def add_utm(url: str, *, source: str, medium: str, campaign: str, content: str | None = None) -> str:
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(k.startswith("utm_") for k, _ in query):
        return url
    query += [("utm_source", source), ("utm_medium", medium), ("utm_campaign", campaign)]
    if content:
        query.append(("utm_content", content))
    return urlunsplit(parts._replace(query=urlencode(query)))


def tag_links(
    text: str,
    *,
    domains: list[str],
    source: str,
    medium: str,
    campaign: str,
    content: str | None = None,
    behind_words: bool = False,
) -> str:
    """Add UTM parameters to every URL in ``text`` that points at one of ``domains``. ``behind_words``: only
    to Markdown links, ``[words](address)``, so that an address people read stays as short as it is."""
    if not text or not domains:
        return text

    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        url = raw.rstrip(_TRAILING)
        tail = raw[len(url) :]
        written_out = text[: match.start()][-2:] != "]("
        if not domain_matches(host_of(url), domains) or (behind_words and written_out):
            return raw
        return add_utm(url, source=source, medium=medium, campaign=campaign, content=content) + tail

    return URL_RE.sub(_replace, text)


def untag_links(text: str) -> str:
    """``text`` with its links as they were before ``tag_links``."""

    def _replace(match: re.Match[str]) -> str:
        url = match.group(0).rstrip(_TRAILING)
        return (strip_utm(url) if "utm_" in url else url) + match.group(0)[len(url) :]

    return URL_RE.sub(_replace, text)


def slug(value: str, max_len: int = 60) -> str:
    return text.slug(value, max_len=max_len)


@dataclass(frozen=True)
class UTMTags:
    source: str
    medium: str
    campaign: str
    content: str


def item_tags(
    cfg: AppConfig, *, kind: str, channel: str, campaign: str, item_id: str, ref: str | None
) -> UTMTags:
    """The UTM tags on an item's own links. The writer sets them; the report uses the same function to tell
    which item a conversion came from, so the two cannot drift apart."""
    if kind == "outreach":
        source, medium = "outreach", "referral"
    else:
        conf = cfg.channels.get(channel)
        source = conf.utm_source if conf and conf.utm_source else channel
        medium = cfg.utm.medium_email if kind == "email_campaign" else cfg.utm.medium_social
    return UTMTags(
        source=source, medium=medium, campaign=slug(campaign), content=slug(ref or item_id[:8], 40)
    )
