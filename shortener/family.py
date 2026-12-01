"""The "shortener script" family adapter.

Arolinks, Mdiskshort, GPLinks, ATLinks and Shortest all run the same server-side
URL-shortener script (the one documented by Vplink): a GET to ``/api`` with
``api`` + ``url`` and optionally ``format=json``. The shared behaviour lives here so
each provider subclass only declares what actually differs — hosts, endpoint path,
parameter names and the response keys it prefers.

Family contract (verified against live hosts on 2026-12-01):

    GET https://<domain>/api?api=<TOKEN>&url=<LONG>&format=json
    200 {"status":"success","shortenedUrl":"https://<domain>/xxxx"}
    200 {"status":"error","message":"Invalid API token","shortenedUrl":""}
    200 (format=text) -> the bare link, or an empty body on error
"""

from __future__ import annotations

import json
from typing import ClassVar

import httpx

from utils import normalize_domain

from .base import (
    PROBE_FAMILY_ERROR,
    PROBE_NOT_FAMILY,
    PROBE_SUCCESS,
    PROBE_UNREACHABLE,
    BaseShortener,
    ProbeResult,
    ShortenerError,
)


class FamilyShortener(BaseShortener):
    """GET-based adapter for the shared shortener-script API."""

    endpoint_path: ClassVar[str] = "/api"
    api_param: ClassVar[str] = "api"
    url_param: ClassVar[str] = "url"
    format_param: ClassVar[str] | None = "format"
    format_value: ClassVar[str] = "json"
    extra_params: ClassVar[dict[str, str]] = {}

    success_words: ClassVar[tuple[str, ...]] = ("success", "ok", "true", "1")
    url_keys: ClassVar[tuple[str, ...]] = (
        "shortenedUrl",
        "shortened_url",
        "shortened",
        "shortUrl",
        "short_url",
        "short",
        "link",
        "url",
        "result",
    )
    message_keys: ClassVar[tuple[str, ...]] = ("message", "error", "errorMessage", "msg")

    def endpoint(self, domain: str) -> str:
        return f"https://{normalize_domain(domain)}{self.endpoint_path}"

    async def shorten(self, domain: str, api_key: str, url: str) -> str:
        host = normalize_domain(domain)
        if not host:
            raise ShortenerError(
                "That does not look like a domain. Send the shortener's own address, like arolinks.com.",
                "bad_request",
            )
        if not api_key:
            raise ShortenerError("An API key is required for this provider.", "bad_request")

        params: dict[str, str] = {self.api_param: api_key, self.url_param: url}
        if self.format_param:
            params[self.format_param] = self.format_value
        params.update(self.extra_params)

        try:
            async with self._client() as client:
                response = await client.get(
                    self.endpoint(host),
                    params=params,
                    headers={"Accept": "application/json, text/plain;q=0.9, */*;q=0.5"},
                )
        except Exception as exc:  # noqa: BLE001 - mapped below
            raise self.network_failure(exc) from exc

        return self.parse_response(response)

    # ------------------------------------------------------------------
    # Live probe (the fallback adapter's verification step)
    # ------------------------------------------------------------------
    async def probe(self, domain: str, api_key: str, url: str) -> ProbeResult:
        """Ask the domain's ``/api`` whether it speaks the family format.

        Never raises: every failure mode is classified so the bot can tell
        "wrong key on a real family API" apart from "not a shortener".
        """
        host = normalize_domain(domain)
        if not host:
            return ProbeResult(PROBE_NOT_FAMILY, message="That does not look like a domain.")

        params: dict[str, str] = {self.api_param: api_key, self.url_param: url}
        if self.format_param:
            params[self.format_param] = "json"
        params.update(self.extra_params)

        try:
            async with self._client() as client:
                response = await client.get(
                    self.endpoint(host),
                    params=params,
                    headers={"Accept": "application/json, text/plain;q=0.9, */*;q=0.5"},
                )
        except Exception as exc:  # noqa: BLE001 - classified, never re-raised
            return ProbeResult(PROBE_UNREACHABLE, detail=type(exc).__name__)

        return self.classify_probe(response)

    def classify_probe(self, response: httpx.Response) -> ProbeResult:
        body = (response.text or "").strip()
        if response.status_code != 200:
            return ProbeResult(
                PROBE_NOT_FAMILY, detail=f"HTTP {response.status_code}"
            )
        if not body:
            return ProbeResult(PROBE_NOT_FAMILY, detail="empty body")

        try:
            payload = json.loads(body)
        except ValueError:
            return ProbeResult(PROBE_NOT_FAMILY, detail="non-JSON body")

        if not isinstance(payload, dict):
            return ProbeResult(PROBE_NOT_FAMILY, detail="JSON without an object")

        status = str(payload.get("status") or payload.get("result_status") or "").lower()
        failed_flag = payload.get("success") is False or payload.get("ok") is False
        link = self._link_from(payload)

        if link and not failed_flag and status in self.success_words:
            return ProbeResult(PROBE_SUCCESS, link=link)

        if failed_flag or status in ("error", "failed", "fail", "0", "false"):
            message = ""
            for key in self.message_keys:
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    message = value.strip()[:220]
                    break
            return ProbeResult(
                PROBE_FAMILY_ERROR,
                message=message or "The shortener API refused the test request.",
                detail=body[:300],
            )

        if status in self.success_words:
            return ProbeResult(
                PROBE_FAMILY_ERROR,
                message="The shortener API reported success but returned no link.",
                detail=body[:300],
            )

        return ProbeResult(PROBE_NOT_FAMILY, detail=body[:300])

    # ------------------------------------------------------------------
    # Response handling
    # ------------------------------------------------------------------
    def parse_response(self, response: httpx.Response) -> str:
        body = (response.text or "").strip()

        if response.status_code != 200:
            raise self.http_failure(response.status_code, body)

        if not body:
            raise ShortenerError(
                "The shortener answered with an empty body. The API key is probably wrong "
                "or the provider blocked this request.",
                "empty",
            )

        try:
            payload = json.loads(body)
        except ValueError:
            return self._parse_text(body)

        if isinstance(payload, str):
            link = self.clean_link(payload)
            if link:
                return link
            raise ShortenerError("The shortener's reply did not contain a link.", "bad_response", body[:200])

        if isinstance(payload, dict):
            status = str(payload.get("status") or payload.get("result_status") or "").lower()
            failed_flag = payload.get("success") is False or payload.get("ok") is False

            link = self._link_from(payload)
            if link and not failed_flag and status not in ("error", "failed", "0", "false"):
                return link

            if failed_flag or status not in self.success_words:
                raise ShortenerError(self._provider_message(payload), "provider", body[:300])

            # Status said success but there was no usable link.
            raise ShortenerError(
                "The shortener reported success but returned no link. "
                "Check the domain and key, then try again.",
                "bad_response",
                body[:300],
            )

        raise ShortenerError(
            "The shortener's reply was not in a format this bot understands.",
            "bad_response",
            body[:300],
        )

    def _link_from(self, payload: dict) -> str | None:
        for key in self.url_keys:
            value = payload.get(key)
            if isinstance(value, dict):
                for nested in ("url", "link", "shortenedUrl", "shortened_url"):
                    link = self.clean_link(value.get(nested))
                    if link:
                        return link
            link = self.clean_link(value)
            if link:
                return link
        nested = payload.get("data")
        if isinstance(nested, dict):
            return self._link_from(nested)
        return None

    def _provider_message(self, payload: dict) -> str:
        for key in self.message_keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return f"The shortener refused the request: {value.strip()[:220]}"
        return (
            "The shortener refused the request without saying why. "
            "Check the API key and that your account is active."
        )

    def _parse_text(self, body: str) -> str:
        lowered = body[:400].lower()
        if lowered.startswith("<!doctype") or "<html" in lowered:
            raise ShortenerError(
                "The shortener answered with a web page instead of an API reply. "
                "That domain is probably not the provider's API host.",
                "bad_response",
                body[:200],
            )
        condensed = body.replace("\r", "").replace("\n", " ").strip()
        if " " in condensed:
            raise ShortenerError(
                "The shortener's reply was not a link.",
                "bad_response",
                body[:200],
            )
        link = self.clean_link(condensed)
        if link:
            return link
        raise ShortenerError(
            "The shortener's reply was not a link. That usually means the API key was rejected.",
            "bad_response",
            body[:200],
        )
