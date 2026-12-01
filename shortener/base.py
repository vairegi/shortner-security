"""Adapter contract shared by every provider.

One rule for the whole package: :meth:`BaseShortener.shorten` returns a shortened
URL string on success or raises :class:`ShortenerError` with a *user-facing*
message. Nothing here ever logs or returns the API key.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

import httpx

from utils import is_valid_http_url, make_http_client, normalize_domain


class ShortenerError(Exception):
    """A shortening attempt failed in a way the user can act on.

    ``kind`` is a stable machine-readable reason, ``message`` is the sentence the
    bot shows. ``detail`` keeps technical context for the server log only.
    """

    def __init__(self, message: str, kind: str = "provider", detail: str | None = None):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.detail = detail

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


PROBE_SUCCESS = "success"
PROBE_FAMILY_ERROR = "family_error"
PROBE_NOT_FAMILY = "not_family"
PROBE_UNREACHABLE = "unreachable"


@dataclass
class ProbeResult:
    """Outcome of a live "is this domain a shortener API?" check.

    ``status`` is one of the four PROBE_* constants. ``message`` carries the
    provider's own sentence for FAMILY_ERROR and a clean user-facing sentence
    otherwise; ``detail`` is for the server log only.
    """

    status: str
    link: str | None = None
    message: str | None = None
    detail: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == PROBE_SUCCESS


class BaseShortener:
    """Base class for provider adapters.

    Subclasses declare ``name`` (stable id), ``label`` (what the UI shows),
    ``hosts`` (domain aliases used for auto-detection) and implement
    :meth:`shorten`.
    """

    name: ClassVar[str] = ""
    label: ClassVar[str] = ""
    hosts: ClassVar[tuple[str, ...]] = ()
    manual_only: ClassVar[bool] = False
    # A fallback adapter is never offered in the picker and never wins
    # auto-detection; it is only used through its probe() when nothing else fits.
    fallback: ClassVar[bool] = False
    docs_url: ClassVar[str] = ""
    assumed: ClassVar[str | None] = None

    # -- helpers ---------------------------------------------------------
    def matches(self, domain: str) -> bool:
        host = normalize_domain(domain)
        if not host:
            return False
        for alias in self.hosts:
            alias = alias.lower().removeprefix("www.")
            if host == alias or host.endswith("." + alias):
                return True
        return False

    def endpoint(self, domain: str) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    @staticmethod
    def clean_link(value: object) -> str | None:
        if not isinstance(value, str):
            return None
        link = value.strip().strip('"').strip("'")
        if not link:
            return None
        if link.startswith("//"):
            link = "https:" + link
        if is_valid_http_url(link):
            return link
        return None

    @staticmethod
    def _client() -> httpx.AsyncClient:
        return make_http_client()

    async def shorten(self, domain: str, api_key: str, url: str) -> str:  # pragma: no cover
        raise NotImplementedError

    async def probe(self, domain: str, api_key: str, url: str) -> ProbeResult:  # pragma: no cover
        """Answer whether ``domain`` speaks this adapter's API (never raises)."""
        raise NotImplementedError

    # -- shared response error mapping ----------------------------------
    @staticmethod
    def http_failure(status_code: int, body: str) -> ShortenerError:
        snippet = (body or "").strip().replace("\n", " ")[:160]
        if status_code in (401, 403):
            return ShortenerError(
                "The shortener rejected the API key (HTTP "
                f"{status_code}). Check the key in your shortener dashboard and try again.",
                "invalid_key",
                snippet,
            )
        if status_code == 404:
            return ShortenerError(
                "The shortener API endpoint was not found (HTTP 404). "
                "This domain may not be the provider you selected.",
                "http",
                snippet,
            )
        if status_code == 429:
            return ShortenerError(
                "The shortener is rate-limiting requests right now. Try again in a minute.",
                "rate_limited",
                snippet,
            )
        if 300 <= status_code < 400:
            return ShortenerError(
                f"The shortener answered with a redirect (HTTP {status_code}) instead of an API reply. "
                "That usually means the domain is not the provider's API host.",
                "http",
                snippet,
            )
        return ShortenerError(
            f"The shortener returned HTTP {status_code}. Try again, then check the domain and key.",
            "http",
            snippet,
        )

    @staticmethod
    def network_failure(exc: Exception) -> ShortenerError:
        if isinstance(exc, httpx.TimeoutException):
            return ShortenerError("The shortener did not answer in time. Try again in a moment.", "timeout")
        if isinstance(exc, httpx.ConnectError):
            return ShortenerError(
                "Could not connect to that domain. Check the spelling — it must be the shortener's own domain.",
                "network",
            )
        return ShortenerError("The shortener could not be reached. Try again in a moment.", "network")
