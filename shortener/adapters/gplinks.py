"""GPLinks — shortener-script family.

Verified live 2026-12-01 on both public hosts:
    GET https://gplinks.com/api?api=TESTKEY&url=…&format=json
    GET https://gplinks.in/api?api=TESTKEY&url=…&format=json
    → 200 {"status":"error","message":"Invalid API token","shortenedUrl":""}

``gplinks.co`` sits behind Cloudflare's bot challenge for datacenter IPs, so it
is not listed as a primary alias — users on that host are told to use
gplinks.com / gplinks.in.
"""

from __future__ import annotations

from ..family import FamilyShortener


class GplinksShortener(FamilyShortener):
    name = "gplinks"
    label = "GPLinks"
    hosts = ("gplinks.com", "gplinks.in")
    endpoint_path = "/api"
    api_param = "api"
    url_param = "url"
    format_param = "format"
    format_value = "json"
    docs_url = "https://gplinks.com"
    assumed = "The gplinks.co host answers with a Cloudflare challenge to datacenter IPs; aliases are .com/.in."
