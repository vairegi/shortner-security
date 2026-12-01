"""Liteshort — the self-hosted open-source shortener (132ikl/liteshort v1.3.0).

Unlike the hosted "shortener script" family, Liteshort has no ``/api`` endpoint:

* ``POST /``            (the web form endpoint) with ``long=<url>`` and optionally
                        ``short=<alias>``; answer is JSON only when the request
                        sends ``Accept: application/json``.
* HTTP Basic auth       ``config.yml`` ``admin_username`` / ``admin_password``.
                        The form-shortening path does not require auth on the
                        upstream project, but many instances run behind a proxy
                        that does — we send it when a key was supplied.
* Reply                 ``{"success": true, "result": "https://host/abc"}``
                        or ``{"success": false, "message": "..."}``.

Self-hosted instances live on arbitrary domains, so this adapter is selected
manually (``manual_only``); auto-detection cannot guess it from a hostname.
"""

from __future__ import annotations

import json

import httpx

from utils import normalize_domain

from ..base import BaseShortener, ShortenerError


class LiteshortShortener(BaseShortener):
    name = "liteshort"
    label = "Liteshort"
    hosts = ("ls.ikl.sh",)
    manual_only = True
    docs_url = "https://github.com/132ikl/liteshort"
    assumed = (
        "Basic-auth handling follows the upstream config (admin_username/admin_password); "
        "instances that disable auth ignore the header."
    )

    def endpoint(self, domain: str) -> str:
        return f"https://{normalize_domain(domain)}/"

    @staticmethod
    def _credentials(api_key: str) -> tuple[str, str]:
        key = (api_key or "").strip()
        if ":" in key:
            user, _, password = key.partition(":")
            return user or "admin", password
        return "admin", key

    async def shorten(self, domain: str, api_key: str, url: str) -> str:
        host = normalize_domain(domain)
        if not host:
            raise ShortenerError(
                "That does not look like a domain. Send your Liteshort address, like short.example.com.",
                "bad_request",
            )

        data = {"long": url}
        auth = None
        if api_key:
            user, password = self._credentials(api_key)
            if password:
                auth = (user, password)

        try:
            async with self._client() as client:
                response = await client.post(
                    self.endpoint(host),
                    data=data,
                    auth=auth,
                    headers={"Accept": "application/json"},
                )
        except Exception as exc:  # noqa: BLE001 - mapped below
            raise self.network_failure(exc) from exc

        return self.parse_response(response, host)

    def parse_response(self, response: httpx.Response, host: str = "") -> str:
        body = (response.text or "").strip()
        if response.status_code in (401, 403):
            raise ShortenerError(
                "Liteshort rejected the login (HTTP "
                f"{response.status_code}). Send the API key as user:password — "
                "the admin username and password from your config.yml.",
                "invalid_key",
                body[:160],
            )
        if response.status_code != 200:
            raise self.http_failure(response.status_code, body)

        if not body:
            raise ShortenerError(
                "Liteshort answered with an empty body. Check the domain — it must be the "
                "instance itself, not its admin panel.",
                "empty",
            )

        try:
            payload = json.loads(body)
        except ValueError:
            lowered = body[:400].lower()
            if "<html" in lowered or lowered.startswith("<!doctype"):
                raise ShortenerError(
                    "That address answered with a web page, not Liteshort's API. "
                    "Check the domain.",
                    "bad_response",
                    body[:200],
                ) from None
            link = self.clean_link(body)
            if link:
                return link
            raise ShortenerError(
                "Liteshort's reply was not a link. Check the domain and API key.",
                "bad_response",
                body[:200],
            )

        if isinstance(payload, dict):
            if payload.get("success") is True:
                for key in ("result", "short", "url", "shortened"):
                    link = self.clean_link(payload.get(key))
                    if link:
                        return link
                raise ShortenerError(
                    "Liteshort reported success but returned no link.",
                    "bad_response",
                    body[:200],
                )
            message = payload.get("message") or payload.get("error")
            if isinstance(message, str) and message.strip():
                cleaned = message.strip()
                kind = "invalid_key" if "auth" in cleaned.lower() or "password" in cleaned.lower() else "provider"
                raise ShortenerError(f"Liteshort refused the request: {cleaned[:220]}", kind, body[:200])
            raise ShortenerError(
                "Liteshort refused the request without a reason. Check your API key.",
                "provider",
                body[:200],
            )

        raise ShortenerError("Liteshort's reply was not in a format this bot understands.", "bad_response", body[:200])
