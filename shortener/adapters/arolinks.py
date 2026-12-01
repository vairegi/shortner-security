"""Arolinks — shortener-script family.

Verified live 2026-12-01:
    GET https://arolinks.com/api?api=TESTKEY&url=…&format=json
    → 200 {"status":"error","message":"Invalid API token","shortenedUrl":""}
The success shape follows the documented family contract
(``{"status":"success","shortenedUrl":…}``).
"""

from __future__ import annotations

from ..family import FamilyShortener


class ArolinksShortener(FamilyShortener):
    name = "arolinks"
    label = "Arolinks"
    hosts = ("arolinks.com",)
    endpoint_path = "/api"
    api_param = "api"
    url_param = "url"
    format_param = "format"
    format_value = "json"
    docs_url = "https://arolinks.com"
