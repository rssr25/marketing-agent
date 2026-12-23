"""Shared HTTP plumbing for adapters: timeouts, retries with backoff, and error classification.

Transient failures (network errors, 408, 425, 429, 5xx) raise :class:`TransientAdapterError`; everything
else non-2xx raises :class:`PermanentAdapterError`. A service that asks for a longer pause than
``MAX_RETRY_WAIT`` (a daily quota, say) gets no retry here: the error says how long it asked to wait.
Error messages include a short slice of the response body but never request headers, so credentials do not
end up in logs.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from marketing_agent import __version__
from marketing_agent.errors import PermanentAdapterError, TransientAdapterError

log = logging.getLogger(__name__)

USER_AGENT = f"marketing-agent/{__version__} (+https://github.com/rssr25/marketing-agent)"
TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504, 529}
MAX_RETRY_WAIT = 60.0


def make_client(timeout: float = 30.0, **kwargs: Any) -> httpx.Client:
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    return httpx.Client(timeout=timeout, headers=headers, follow_redirects=False, **kwargs)


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        return max(float(value), 0.0)
    except ValueError:
        return None  # an HTTP date: fall back to the usual backoff


def _duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 2:
        return f"{seconds:.0f} seconds"
    if minutes < 120:
        return f"{minutes} minutes"
    return f"{minutes // 60} h {minutes % 60:02d} min"


def request(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    retries: int = 2,
    backoff: float = 1.0,
    service: str = "provider",
    **kwargs: Any,
) -> httpx.Response:
    for attempt in range(retries + 1):
        delay = backoff * (2**attempt)
        cause: Exception | None = None
        try:
            response = client.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            error = TransientAdapterError(f"{service}: request timed out ({method} {url})")
            cause = exc
        except httpx.HTTPError as exc:
            error = TransientAdapterError(
                f"{service}: network error {exc.__class__.__name__} ({method} {url})"
            )
            cause = exc
        else:
            if response.is_success:
                return response
            snippet = response.text[:500].replace("\n", " ")
            message = f"{service}: HTTP {response.status_code} for {method} {url}: {snippet}"
            if response.status_code not in TRANSIENT_STATUS:
                raise PermanentAdapterError(message, status=response.status_code)
            wait = _retry_after(response)
            if wait is not None and wait > MAX_RETRY_WAIT:
                raise TransientAdapterError(
                    f"{message} (the service asks to wait {_duration(wait)} before trying again)",
                    status=response.status_code,
                )
            error = TransientAdapterError(message, status=response.status_code)
            if wait is not None:
                delay = wait
        if attempt < retries:
            log.warning("%s; retrying in %.1fs", error, delay)
            time.sleep(delay)
            continue
        raise error from cause
    raise AssertionError("unreachable")  # pragma: no cover


def unreachable(url: str, exc: httpx.HTTPError) -> str:
    """Why an address did not open, for the person who gave it or who reads the message it stands in."""
    if isinstance(exc, httpx.TimeoutException):
        return f"{url} takes too long to answer. Try again later"
    if "certificate" in str(exc).lower():
        return f"{url} cannot prove that it is the right website: its certificate is not valid"
    if isinstance(exc, httpx.ConnectError):
        return f"nothing answers at {url}. Is the address right?"
    return f"{url} did not open ({exc.__class__.__name__})"


def json_or_empty(response: httpx.Response) -> Any:
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        return {}
