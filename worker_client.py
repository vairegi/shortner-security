"""HTTP client for our Cloudflare Worker (the anti-bypass gate).

The backend talks to the Worker only for the gate: ``/api/grant`` before the
provider is called and ``/api/protect`` afterwards. User shortener API keys never
leave this service.
"""

from __future__ import annotations

from utils import cfg, make_http_client


class WorkerError(Exception):
    """Any failure talking to the Worker, already phrased for a log line."""

    def __init__(self, message: str, kind: str = "unreachable", detail: str | None = None):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.detail = detail


class WorkerClient:
    def __init__(self, base_url: str | None = None, secret: str | None = None, timeout: float | None = None):
        self.base_url = (base_url if base_url is not None else cfg("CF_WORKER_URL")).rstrip("/")
        self.secret = secret if secret is not None else cfg("CF_WORKER_SECRET")
        self.timeout = timeout

    # ------------------------------------------------------------------
    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.secret)

    def _headers(self) -> dict[str, str]:
        return {"x-shared-secret": self.secret, "content-type": "application/json"}

    async def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        if not self.configured:
            raise WorkerError("Protection service is not configured", "unconfigured")
        url = f"{self.base_url}{path}"
        try:
            async with make_http_client(self.timeout) as client:
                if method == "GET":
                    response = await client.get(url, headers=self._headers())
                else:
                    response = await client.post(url, headers=self._headers(), json=payload or {})
        except Exception as exc:  # noqa: BLE001
            raise WorkerError(
                f"Protection service unreachable ({type(exc).__name__})", "unreachable", str(exc)[:200]
            ) from exc

        body = (response.text or "").strip()
        data: dict = {}
        if body:
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    data = parsed
            except ValueError:
                data = {}

        if response.status_code == 401 or response.status_code == 403:
            raise WorkerError(
                data.get("error") or "Protection service rejected our shared secret",
                "rejected",
                body[:200],
            )
        if response.status_code >= 400 or data.get("ok") is False:
            raise WorkerError(
                data.get("error") or f"Protection service returned HTTP {response.status_code}",
                "http",
                body[:200],
            )
        if not body:
            raise WorkerError("Protection service returned an empty reply", "bad_response")
        return data

    # ------------------------------------------------------------------
    async def grant(self, final_url: str, ref_hosts: list[str]) -> dict:
        """Mint a return-bound grant. Returns the Worker's grant payload."""
        data = await self._request(
            "POST", "/api/grant", {"final_url": final_url, "ref_hosts": list(ref_hosts)}
        )
        if not data.get("grant_slug") or not data.get("finish2_url"):
            raise WorkerError("Protection service returned an incomplete grant", "bad_response")
        return data

    async def protect(self, destination: str, grant_slug: str) -> dict:
        """Wrap the provider's short link in a public Worker slug."""
        data = await self._request(
            "POST", "/api/protect", {"destination": destination, "grant_slug": grant_slug}
        )
        if not data.get("public_url"):
            raise WorkerError("Protection service returned no public link", "bad_response")
        return data

    async def status(self) -> dict:
        return await self._request("POST", "/api/status", {})

    async def health(self) -> dict:
        return await self._request("GET", "/api/health")
