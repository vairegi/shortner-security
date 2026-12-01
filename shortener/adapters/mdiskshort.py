"""Mdiskshort — shortener-script family.

Verified live 2026-12-01:
    GET https://mdiskshort.in/api?api=TESTKEY&url=…&format=json
    → 200 {"status":"error","message":"Invalid API token","shortenedUrl":""}
"""

from __future__ import annotations

from ..family import FamilyShortener


class MdiskshortShortener(FamilyShortener):
    name = "mdiskshort"
    label = "Mdiskshort"
    hosts = ("mdiskshort.in", "mdiskshort.com")
    endpoint_path = "/api"
    api_param = "api"
    url_param = "url"
    format_param = "format"
    format_value = "json"
    docs_url = "https://mdiskshort.in"
