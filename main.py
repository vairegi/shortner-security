"""FastAPI entry point: Telegram webhook, health check and the shortening API.

Two shortening routes share one pipeline:

* ``POST /api/shorten`` — our native JSON API (``X-API-Key`` header).
* ``GET  /api/shorten/compat`` — family-format API for AD-FILE-SHARE and any
  other shortener-script client (``?api=…&url=…&format=json|text``).
  ``GET /api/shorten`` is an alias of it, so a client whose base URL is
  ``https://<service>/api/shorten`` works without being reconfigured.

Nothing here lets a bot or webhook failure take the process down: startup
retries Telegram with backoff, then keeps serving HTTP with a background
retry, and ``/health`` reports exactly what is running.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from telegram import Update

import db
from bot import (
    BOT_RETRY_INTERVAL,
    build_application,
    set_webhook,
    start_application_with_retry,
)
from shortener import ShortenerError, shorten
from utils import (
    cfg,
    decrypt_secret,
    esc,
    is_valid_http_url,
    log_secret_key_status,
    normalize_domain,
    utcnow,
)
from worker_client import WorkerClient, WorkerError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
)
log = logging.getLogger("avbypass")

SERVICE = "avbypass-bot"
VERSION = "2.0.0"

_STARTED_AT = time.time()
_health_self_test_logged = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.bot_status = "starting"
    app.state.bot_retry = None
    await db.init()
    log_secret_key_status()

    application = None
    try:
        application = build_application()
    except Exception as exc:  # noqa: BLE001 - e.g. BOT_TOKEN missing: keep the API up
        log.error("bot application could not be built: %s", exc)
        app.state.bot_status = "error"

    if application is not None:
        app.state.application = application
        if await _start_bot_and_webhook(application, app.state):
            app.state.bot_status = "ok"
        else:
            app.state.bot_status = "error"
            app.state.bot_retry = asyncio.create_task(
                _bot_retry_loop(app.state, application)
            )

    log.info("service started")
    try:
        yield
    finally:
        task = getattr(app.state, "bot_retry", None)
        if task is not None:
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 - cancellation is expected here
                pass
        if application is not None:
            try:
                await application.stop()
                await application.shutdown()
            except Exception:  # noqa: BLE001
                log.warning("application shutdown raised")
        await db.close()


async def _start_bot_and_webhook(application, state) -> bool:
    """Start the bot (with retries) and register the webhook. Never raises."""
    if not await start_application_with_retry(application):
        return False
    try:
        await set_webhook(application)
    except Exception as exc:  # noqa: BLE001 - a bad webhook must not kill the service
        log.error("webhook registration failed: %s", exc)
        return False
    return True


async def _bot_retry_loop(state, application) -> None:
    """Every 60 s: try Telegram again until the bot is up and the webhook is set."""
    while True:
        await asyncio.sleep(BOT_RETRY_INTERVAL)
        log.info("retrying Telegram startup")
        try:
            if await _start_bot_and_webhook(application, state):
                state.bot_status = "ok"
                log.info("bot recovered; webhook registered")
                return
        except Exception as exc:  # noqa: BLE001 - the retry loop itself must survive
            log.warning("bot retry failed: %s", type(exc).__name__)
        state.bot_status = "error"


app = FastAPI(title="AV Bypass — Link Protection", version=VERSION, lifespan=lifespan)


class ShortenRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=4000)


def _error(status: int, message: str, code: str = "failed") -> JSONResponse:
    return JSONResponse({"error": message, "status": "failed", "code": code}, status_code=status)


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    detail = "Invalid request body — send {\"url\": \"https://example.com\"}"
    return _error(400, detail, "invalid_body")


# ---------------------------------------------------------------------------
# Telegram webhook
# ---------------------------------------------------------------------------


@app.post("/webhook")
async def webhook(request: Request) -> dict[str, Any]:
    secret = cfg("WEBHOOK_SECRET")
    provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if secret and not hmac.compare_digest(provided, secret):
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)  # type: ignore[return-value]

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return {"ok": True}

    application = getattr(request.app.state, "application", None)
    if application is None:
        return {"ok": True}

    update = Update.de_json(payload, getattr(application, "bot", None))
    if update is not None:
        asyncio.create_task(_process_update(application, update))
    return {"ok": True}


async def _process_update(application, update: Update) -> None:
    try:
        await application.process_update(update)
    except Exception:  # noqa: BLE001 - a handler bug must not surface to Telegram
        log.exception("update processing failed")


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


async def _evaluate_health(bot_status: str) -> tuple[dict[str, Any], int]:
    """One cheap probe: a real Mongo ping, nothing aggregated."""
    body: dict[str, Any] = {
        "service": SERVICE,
        "status": "ok",
        "version": VERSION,
        "uptime_s": int(time.time() - _STARTED_AT),
        "db": "ok",
        "bot": bot_status,
        "time": utcnow().isoformat(),
        # Kept from v1 so existing monitors/dashboards keep reading the same keys.
        "database": "connected",
        "worker_configured": bool(cfg("CF_WORKER_URL") and cfg("CF_WORKER_SECRET")),
    }
    try:
        await db.ping()
    except Exception as exc:  # noqa: BLE001
        body.update(
            {
                "status": "error",
                "db": "error",
                "database": "unreachable",
                "detail": type(exc).__name__,
            }
        )
        return body, 503
    return body, 200


@app.api_route("/health", methods=["GET", "HEAD"])
async def health(request: Request):
    global _health_self_test_logged
    bot_status = getattr(request.app.state, "bot_status", "starting")
    body, code = await _evaluate_health(bot_status)
    if code == 200 and not _health_self_test_logged:
        _health_self_test_logged = True
        log.info("health self-test ok")
    if request.method.upper() == "HEAD":
        # Same status and content type as GET, no body (platform probes use HEAD).
        return Response(status_code=code, media_type="application/json")
    return JSONResponse(body, status_code=code)


@app.api_route("/", methods=["GET", "HEAD"])
async def root(request: Request):
    body = {
        "service": SERVICE,
        "status": "ok",
        "version": VERSION,
        "endpoints": ["/health", "/webhook", "/api/shorten", "/api/shorten/compat"],
    }
    if request.method.upper() == "HEAD":
        return Response(status_code=200, media_type="application/json")
    return JSONResponse(body)


# ---------------------------------------------------------------------------
# Shortening API — one pipeline, two shapes
# ---------------------------------------------------------------------------


@dataclass
class PipelineResult:
    ok: bool
    public_url: str = ""
    message: str = ""
    code: str = "failed"
    status: int = 502


@app.post("/api/shorten")
async def api_shorten(payload: ShortenRequest, request: Request) -> JSONResponse:
    provided = (request.headers.get("X-API-Key") or "").strip()
    if not provided:
        return _error(401, "Missing X-API-Key header", "missing_key")

    doc = await db.find_by_api_key(provided)
    stored = (doc or {}).get("our_api_key", "")
    if doc is None or not stored or not hmac.compare_digest(stored, provided):
        return _error(401, "Invalid API key", "invalid_key")

    url = (payload.url or "").strip()
    if not is_valid_http_url(url):
        await db.log_call(
            our_api_key=stored,
            user_id=doc.get("user_id"),
            original_url=url[:1000],
            shortened_url=None,
            status="failed",
            error_message="Invalid url — must be an absolute http(s) link",
        )
        await db.bump_counters(stored, False)
        return _error(400, "Invalid url — must be an absolute http(s) link", "invalid_url")

    result = await run_pipeline(request.app.state, doc, url)
    if result.ok:
        return JSONResponse({"shortened_url": result.public_url, "status": "success"})
    return _error(result.status, result.message, result.code)


def _wants_text(format_value: str | None) -> bool:
    """Anything other than an explicit ``text`` gets the JSON family shape."""
    return str(format_value or "").strip().lower() == "text"


def _family_error(message: str, fmt: str) -> Response:
    """Application-level failures are HTTP 200 so a family client can parse them."""
    if fmt == "text":
        return Response(content="", status_code=200, media_type="text/plain")
    return JSONResponse({"status": "error", "message": message}, status_code=200)


def _family_success(link: str, fmt: str) -> Response:
    if fmt == "text":
        return Response(content=link, status_code=200, media_type="text/plain")
    return JSONResponse({"status": "success", "shortenedUrl": link}, status_code=200)


@app.get("/api/shorten/compat")
async def api_shorten_compat(request: Request):
    return await _compat_shorten(request)


@app.get("/api/shorten")
async def api_shorten_compat_alias(request: Request):
    """Alias: a family client whose base is ``/api/shorten`` keeps working."""
    return await _compat_shorten(request)


async def _compat_shorten(request: Request) -> Response:
    fmt = "text" if _wants_text(request.query_params.get("format")) else "json"
    provided = (request.query_params.get("api") or "").strip()
    if not provided:
        return _family_error(
            "Missing api key — send ?api=<your key>&url=<url>", fmt
        )

    try:
        doc = await db.find_by_api_key(provided)
    except Exception as exc:  # noqa: BLE001 - genuinely unhandled -> 500
        log.exception("compat lookup failed")
        return _family_server_error(exc, fmt)

    stored = (doc or {}).get("our_api_key", "")
    if doc is None or not stored or not hmac.compare_digest(stored, provided):
        return _family_error("Invalid API key", fmt)

    url = (request.query_params.get("url") or "").strip()
    if not is_valid_http_url(url):
        await db.log_call(
            our_api_key=stored,
            user_id=doc.get("user_id"),
            original_url=url[:1000],
            shortened_url=None,
            status="failed",
            error_message="Invalid url — must be an absolute http(s) link",
        )
        await db.bump_counters(stored, False)
        return _family_error("Invalid url — must be an absolute http(s) link", fmt)

    try:
        result = await run_pipeline(request.app.state, doc, url)
    except Exception as exc:  # noqa: BLE001 - 500 only for the truly unexpected
        log.exception("compat pipeline failed")
        return _family_server_error(exc, fmt)

    if result.ok:
        return _family_success(result.public_url, fmt)
    return _family_error(result.message, fmt)


def _family_server_error(exc: Exception, fmt: str) -> Response:
    if fmt == "text":
        return Response(content="", status_code=500, media_type="text/plain")
    return JSONResponse(
        {"status": "error", "message": f"Internal error ({type(exc).__name__})"},
        status_code=500,
    )


async def run_pipeline(state, doc: dict, url: str) -> PipelineResult:
    """Worker grant -> provider shorten -> worker protect. Never returns an unprotected link."""
    key = doc["our_api_key"]
    user_id = doc.get("user_id")
    domain = doc.get("shortener_domain", "")
    provider_id = doc.get("provider_id") or _provider_id_for(doc.get("shortener_name", ""))

    worker = WorkerClient()
    try:
        ref_host = normalize_domain(domain)
        grant = await worker.grant(final_url=url, ref_hosts=[ref_host] if ref_host else [])
    except WorkerError as exc:
        log.warning("worker grant failed for %s: %s", key[:8], exc.message)
        await _fail(state, doc, url, f"Protection layer unavailable: {exc.message}", "worker_unavailable")
        return PipelineResult(
            ok=False,
            message="Protection layer is unavailable — no link was created. Try again in a moment.",
            code="worker_unavailable",
            status=502,
        )

    try:
        plain_key = decrypt_secret(doc.get("shortener_api_key", ""))
    except RuntimeError as exc:
        await _fail(state, doc, url, str(exc), "credential_error")
        return PipelineResult(
            ok=False,
            message="This site's stored API key cannot be used — re-add the site.",
            code="credential_error",
            status=502,
        )

    try:
        short_link = await shorten(provider_id, domain, plain_key, grant["finish2_url"])
    except ShortenerError as exc:
        log.warning("provider shorten failed for %s: %s", key[:8], exc.kind)
        await _fail(state, doc, url, exc.message, "provider_error")
        return PipelineResult(ok=False, message=exc.message, code="provider_error", status=502)
    except Exception as exc:  # noqa: BLE001
        log.exception("unexpected provider error")
        await _fail(state, doc, url, f"Unexpected provider error ({type(exc).__name__})", "provider_error")
        return PipelineResult(
            ok=False,
            message="The shortener failed unexpectedly. Try again.",
            code="provider_error",
            status=502,
        )

    try:
        protected = await worker.protect(destination=short_link, grant_slug=grant["grant_slug"])
    except WorkerError as exc:
        log.warning("worker protect failed for %s: %s", key[:8], exc.message)
        await _fail(state, doc, url, f"Protection layer unavailable: {exc.message}", "worker_unavailable")
        return PipelineResult(
            ok=False,
            message="Protection layer is unavailable — no link was created. Try again in a moment.",
            code="worker_unavailable",
            status=502,
        )

    public_url = protected["public_url"]
    await db.log_call(
        our_api_key=key,
        user_id=user_id,
        original_url=url[:1000],
        shortened_url=public_url,
        status="success",
    )
    await db.bump_counters(key, True)
    return PipelineResult(ok=True, public_url=public_url, code="ok", status=200)


def _provider_id_for(label: str) -> str:
    """Map a stored provider label back to its adapter id."""
    from shortener import PROVIDERS

    for name, provider in PROVIDERS.items():
        if provider.label.lower() == str(label).strip().lower():
            return name
    return str(label)


async def _fail(state, doc: dict, url: str, reason: str, code: str) -> None:
    key = doc["our_api_key"]
    user_id = doc.get("user_id")
    await db.log_call(
        our_api_key=key,
        user_id=user_id,
        original_url=url[:1000],
        shortened_url=None,
        status="failed",
        error_message=reason[:300],
    )
    await db.bump_counters(key, False)
    await _notify(state, int(user_id or 0), doc, reason)


async def _notify(state, user_id: int, doc: dict, reason: str) -> None:
    """Honour the per-user notification preference with a quiet DM on failure."""
    if not user_id:
        return
    try:
        prefs = await db.get_user_settings(user_id)
    except Exception:  # noqa: BLE001
        return
    if not prefs.get("notifications", True):
        return
    application = getattr(state, "application", None)
    bot = getattr(application, "bot", None)
    if bot is None:
        return
    try:
        await bot.send_message(
            chat_id=user_id,
            text=(
                "⚠️ <b>A call failed</b>\n"
                "───────────────\n"
                f"🌐 {esc(doc.get('shortener_name'))} · <code>{esc(doc.get('shortener_domain'))}</code>\n"
                f"✖ {esc(reason[:300])}\n\n"
                "<i>Turn failure notices off in ⚙️ Settings.</i>"
            ),
            parse_mode="HTML",
        )
    except Exception:  # noqa: BLE001 - notifications are best-effort
        log.info("failure notification could not be delivered")
