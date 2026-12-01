"""ATLinks — shortener-script family.

Verified live 2026-12-01:
    GET https://atglinks.com/api?api=TESTKEY&url=…&format=json
    → 200 {"status":"error","message":"Invalid API token","shortenedUrl":""}
    GET …&format=text → 200 with an empty body on error (family behaviour:
    the text format prints only the link and nothing when it fails).

``atlinks.in`` does not resolve and ``atlinks.com`` is a parked 404, so
``atglinks.com`` is the only host we claim.
"""

from __future__ import annotations

from ..family import FamilyShortener


class AtlinksShortener(FamilyShortener):
    name = "atlinks"
    label = "ATLinks"
    hosts = ("atglinks.com",)
    endpoint_path = "/api"
    api_param = "api"
    url_param = "url"
    format_param = "format"
    format_value = "json"
    docs_url = "https://atglinks.com"
    assumed = "Only atglinks.com is a live host; atlinks.in/.com do not serve the API."
