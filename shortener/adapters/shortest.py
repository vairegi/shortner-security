"""Shortest — shortener-script family ("shortest.io style").

Documentation status (2026-12-01): shortest.io is a parked domain offered for
sale and serves no developer documentation. Its legacy ``/api`` route still
answers, but redirects the browser to ``/lander`` (the sale page) instead of
returning JSON for an unknown key, so the success shape could not be observed.

Implementation therefore uses the family-standard contract:
    GET https://<domain>/api?api=<TOKEN>&url=<LONG>&format=json
    success → {"status":"success","shortenedUrl":"https://<domain>/xxxx"}
    error   → {"status":"error","message":"…"}
which is what every other host in this family returned in testing.
"""

from __future__ import annotations

from ..family import FamilyShortener


class ShortestShortener(FamilyShortener):
    name = "shortest"
    label = "Shortest"
    hosts = ("shortest.io",)
    endpoint_path = "/api"
    api_param = "api"
    url_param = "url"
    format_param = "format"
    format_value = "json"
    docs_url = "https://shortest.io"
    assumed = (
        "Docs unavailable (domain is parked as of 2026-12-01): endpoint, params and "
        "success keys follow the family-standard contract rather than Shortest's own docs."
    )
