"""Link handling: find URLs in text and tag your own links with UTM parameters, so the Analyst can tell which
channel and campaign brought each registration."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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
) -> str:
    """Add UTM parameters to every URL in ``text`` that points at one of ``domains``."""
    if not text or not domains:
        return text

    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        url = raw.rstrip(_TRAILING)
        tail = raw[len(url) :]
        if not domain_matches(host_of(url), domains):
            return raw
        return add_utm(url, source=source, medium=medium, campaign=campaign, content=content) + tail

    return URL_RE.sub(_replace, text)


def slug(value: str, max_len: int = 60) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return cleaned[:max_len] or "item"
