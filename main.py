"""FastAPI entry point: Telegram webhook, health check and the shortening API."""

from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from telegram import Update

import db
from bot import build_application, set_webhook
from shortener import ShortenerError, shorten
from utils import cfg, decrypt_secret, esc, is_valid_http_url, normalize_domain, utcnow
from worker_client import WorkerClient, WorkerError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
)
log = logging.getLogger("avbypass")

SERVICE = "avbypass-bot"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init()
    application = build_application()
    await application.initialize()
    await application.start()
    app.state.application = application
    try:
        await set_webhook(application)
    except Exception as exc:  # noqa: BLE001 - a bad webhook must not kill the service
        log.error("webhook registration failed: %s", exc)
    log.info("service started")
    try:
        yield
    finally:
        try:
            await application.stop()
            await application.shutdown()
        except Exception:  # noqa: BLE001
            log.warning("application shutdown raised")
        await db.close()


app = FastAPI(title="AV Bypass — Link Protection", version="1.0.0", lifespan=lifespan)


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


@app.get("/health")
async def health() -> JSONResponse:
    body: dict[str, Any] = {
        "service": SERVICE,
        "status": "ok",
        "time": utcnow().isoformat(),
        "worker_configured": bool(cfg("CF_WORKER_URL") and cfg("CF_WORKER_SECRET")),
    }
    try:
        await db.ping()
        body["database"] = "connected"
    except Exception as exc:  # noqa: BLE001
        body["database"] = "unreachable"
        body["status"] = "degraded"
        body["detail"] = type(exc).__name__
        return JSONResponse(body, status_code=503)
    return JSONResponse(body)


# ---------------------------------------------------------------------------
# Shortening API
# ---------------------------------------------------------------------------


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

    return await run_pipeline(request.app.state, doc, url)


async def run_pipeline(state, doc: dict, url: str) -> JSONResponse:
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
        return _error(
            502,
            "Protection layer is unavailable — no link was created. Try again in a moment.",
            "worker_unavailable",
        )

    try:
        plain_key = decrypt_secret(doc.get("shortener_api_key", ""))
    except RuntimeError as exc:
        await _fail(state, doc, url, str(exc), "credential_error")
        return _error(502, "This site's stored API key cannot be used — re-add the site.", "credential_error")

    try:
        short_link = await shorten(provider_id, domain, plain_key, grant["finish2_url"])
    except ShortenerError as exc:
        log.warning("provider shorten failed for %s: %s", key[:8], exc.kind)
        await _fail(state, doc, url, exc.message, "provider_error")
        return _error(502, exc.message, "provider_error")
    except Exception as exc:  # noqa: BLE001
        log.exception("unexpected provider error")
        await _fail(state, doc, url, f"Unexpected provider error ({type(exc).__name__})", "provider_error")
        return _error(502, "The shortener failed unexpectedly. Try again.", "provider_error")

    try:
        protected = await worker.protect(destination=short_link, grant_slug=grant["grant_slug"])
    except WorkerError as exc:
        log.warning("worker protect failed for %s: %s", key[:8], exc.message)
        await _fail(state, doc, url, f"Protection layer unavailable: {exc.message}", "worker_unavailable")
        return _error(
            502,
            "Protection layer is unavailable — no link was created. Try again in a moment.",
            "worker_unavailable",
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
    return JSONResponse({"shortened_url": public_url, "status": "success"})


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


@app.get("/")
async def root() -> dict[str, Any]:
    return {
        "service": SERVICE,
        "status": "ok",
        "endpoints": ["/health", "/webhook", "/api/shorten"],
    }
