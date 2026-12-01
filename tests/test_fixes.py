"""Tests for the v2 fixes: compat API, generic family adapter, uptime & startup.

Run from the project root:

    python -m pytest tests -q

Nothing touches the network: mongomock-motor backs Mongo and httpx.MockTransport
stands in for the Worker and every provider.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient
from telegram.error import BadRequest, TimedOut

# --- environment must exist before the app modules are imported -------------
os.environ.setdefault("BOT_TOKEN", "123456:test-token")
os.environ.setdefault("SECRET_KEY", Fernet.generate_key().decode())
os.environ.setdefault("MONGO_DB_NAME", "avbypass_test")
os.environ.setdefault("OWNER_ID", "9001")
os.environ.setdefault("OUR_WEB_URL", "https://bot.test")
os.environ.setdefault("WEBHOOK_SECRET", "hook-secret")
os.environ.setdefault("CF_WORKER_URL", "https://worker.test")
os.environ.setdefault("CF_WORKER_SECRET", "shared-secret")
os.environ.setdefault("API_KEY_PREFIX", "av_botz_")

import bot as bot_module  # noqa: E402
import db  # noqa: E402
import handlers  # noqa: E402
import main  # noqa: E402
import ui  # noqa: E402
import utils  # noqa: E402
from shortener import (  # noqa: E402
    GENERIC,
    PROVIDER_ORDER,
    detect_provider,
    get_provider,
    probe,
    provider_choices,
)
from utils import decrypt_secret, derive_fernet_key, encrypt_secret  # noqa: E402

USER_ID = 515151


# ---------------------------------------------------------------------------
# Fake Telegram objects
# ---------------------------------------------------------------------------


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[SimpleNamespace] = []
        self.edits: list[SimpleNamespace] = []
        self.history: list[str] = []

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode=None, **kwargs):
        self.sent.append(SimpleNamespace(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode=parse_mode))
        self.history.append(text)
        return SimpleNamespace(chat_id=chat_id, message_id=len(self.sent), text=text)

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None, parse_mode=None, **kwargs):
        self.edits.append(SimpleNamespace(chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup))
        self.history.append(text)
        return SimpleNamespace(chat_id=chat_id, message_id=message_id, text=text)

    def last_text(self) -> str:
        return self.history[-1] if self.history else ""

    def all_text(self) -> str:
        return "\n".join(self.history)


class FakeQuery:
    def __init__(self, data: str, chat, message_id: int = 10):
        self.data = data
        self.message = SimpleNamespace(chat=chat, message_id=message_id, text=None)
        self.answered = False

    async def answer(self, *args, **kwargs):
        self.answered = True


def make_update(*, user_id=USER_ID, text=None, data=None, chat_type="private"):
    chat = SimpleNamespace(id=user_id, type=chat_type)
    user = SimpleNamespace(id=user_id, username="alice", full_name="Alice A", first_name="Alice")
    message = SimpleNamespace(chat=chat, message_id=10, text=text)
    query = FakeQuery(data, chat) if data is not None else None
    return SimpleNamespace(
        effective_user=user,
        effective_chat=chat,
        effective_message=message,
        message=message,
        callback_query=query,
        update_id=1,
    )


def make_context():
    return SimpleNamespace(bot=FakeBot(), user_data={}, args=[], error=None)


def button_labels(markup) -> list[str]:
    if markup is None:
        return []
    return [button.text for row in markup.inline_keyboard for button in row]


# ---------------------------------------------------------------------------
# Fake provider + fake Worker
# ---------------------------------------------------------------------------

STATE: dict = {}


def reset_state() -> None:
    STATE.clear()
    STATE.update({"provider": "ok", "worker": "ok", "provider_calls": [], "worker_calls": []})


def _json(payload, status=200):
    return httpx.Response(status, json=payload, headers={"content-type": "application/json"})


def _body(request: httpx.Request):
    if not request.content:
        return {}
    try:
        return json.loads(request.content)
    except ValueError:
        return {}


def transport_handler(request: httpx.Request) -> httpx.Response:
    if request.url.host == "worker.test":
        return worker_handler(request)
    return provider_handler(request)


def provider_handler(request: httpx.Request) -> httpx.Response:
    STATE["provider_calls"].append(
        {"method": request.method, "url": str(request.url), "host": request.url.host}
    )
    behaviour = STATE["provider"]
    if behaviour == "timeout":
        raise httpx.ConnectTimeout("simulated timeout", request=request)
    if behaviour == "connect_error":
        raise httpx.ConnectError("simulated refusal", request=request)
    if behaviour == "http500":
        return httpx.Response(500, text="upstream boom", headers={"content-type": "text/plain"})
    if behaviour == "error_payload":
        return _json({"status": "error", "message": "Invalid API token", "shortenedUrl": ""})
    if behaviour == "html":
        return httpx.Response(200, text="<!doctype html><html>not an api</html>", headers={"content-type": "text/html"})
    if behaviour == "text":
        return httpx.Response(200, text=f"https://{request.url.host}/txt99", headers={"content-type": "text/plain"})
    return _json({"status": "success", "shortenedUrl": f"https://{request.url.host}/abc123"})


def worker_handler(request: httpx.Request) -> httpx.Response:
    STATE["worker_calls"].append({"path": request.url.path, "body": _body(request)})
    if STATE["worker"] == "down":
        raise httpx.ConnectError("worker refused", request=request)
    if request.url.path == "/api/grant":
        return _json(
            {
                "ok": True,
                "grant_slug": "grant00000000001",
                "finish2_url": "https://worker.test/finish2?s=grant00000000001&t=tokentokentoken",
                "expires_at": 4_000_000_000_000,
            }
        )
    if request.url.path == "/api/protect":
        if STATE["worker"] == "protect_down":
            raise httpx.ConnectError("worker refused", request=request)
        return _json({"ok": True, "slug": "Ab12Cd34", "public_url": "https://worker.test/Ab12Cd34"})
    return _json({"ok": False, "error": "not_found"}, 404)


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


async def fresh() -> AsyncMongoMockClient:
    client = AsyncMongoMockClient()
    db.use_client(client, "avbypass_test")
    await db.ensure_indexes()
    reset_state()
    utils.set_http_transport(httpx.MockTransport(transport_handler))
    return client


async def api_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://bot.test")


async def add_site(user_id=USER_ID, domain="arolinks.com", key="live-key", provider=None):
    provider = provider or detect_provider(domain)
    await db.upsert_user(user_id, f"user{user_id}", f"User {user_id}")
    return await db.add_shortener(
        user_id=user_id,
        shortener_name=get_provider(provider).label,
        shortener_domain=domain,
        provider_id=provider,
        shortener_api_key_enc=utils.encrypt_secret(key),
        shortener_api_key_hint=utils.mask_secret(key),
        our_web_url="https://bot.test/api/shorten",
    )


def run(coro_fn):
    return asyncio.run(coro_fn())


# ---------------------------------------------------------------------------
# FIX 2 — compat endpoint
# ---------------------------------------------------------------------------


def test_compat_success_json_and_counters():
    async def scenario():
        await fresh()
        site = await add_site()
        async with await api_client() as client:
            response = await client.get(
                "/api/shorten/compat",
                params={"api": site["our_api_key"], "url": "https://example.com/target", "format": "json"},
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "success"
        assert body["shortenedUrl"] == "https://worker.test/Ab12Cd34"

        provider_call = STATE["provider_calls"][0]["url"]
        assert "finish2" in provider_call.replace("%3F", "?").replace("%3D", "=")

        after = await db.get_shortener(USER_ID, site["our_api_key"])
        assert after["total_calls"] == 1 and after["successful_calls"] == 1

        log_doc = await db.col(db.CALL_LOGS).find_one({"our_api_key": site["our_api_key"]})
        assert log_doc["status"] == "success"
        assert log_doc["shortened_url"] == "https://worker.test/Ab12Cd34"

    run(scenario)


def test_compat_success_text_is_bare_url():
    async def scenario():
        await fresh()
        site = await add_site()
        async with await api_client() as client:
            response = await client.get(
                "/api/shorten/compat",
                params={"api": site["our_api_key"], "url": "https://example.com/x", "format": "text"},
            )
        assert response.status_code == 200
        assert response.text == "https://worker.test/Ab12Cd34"
        assert response.headers["content-type"].startswith("text/plain")
        with pytest.raises(ValueError):
            json.loads(response.text)

    run(scenario)


def test_compat_invalid_and_missing_key():
    async def scenario():
        await fresh()
        site = await add_site()
        async with await api_client() as client:
            wrong = await client.get(
                "/api/shorten/compat",
                params={"api": "av_botz_wrong", "url": "https://example.com/x", "format": "json"},
            )
            missing = await client.get("/api/shorten/compat", params={"url": "https://example.com/x"})
            wrong_text = await client.get(
                "/api/shorten/compat",
                params={"api": "av_botz_wrong", "url": "https://example.com/x", "format": "text"},
            )
        assert wrong.status_code == 200
        assert wrong.json()["status"] == "error" and "Invalid API key" in wrong.json()["message"]
        assert missing.status_code == 200 and missing.json()["status"] == "error"
        # The family's text mode answers an empty body on failure.
        assert wrong_text.status_code == 200 and wrong_text.text == ""
        assert STATE["provider_calls"] == []
        assert await db.calls_total() == 0

    run(scenario)


def test_compat_bad_url_is_a_family_error_and_logged():
    async def scenario():
        await fresh()
        site = await add_site()
        async with await api_client() as client:
            response = await client.get(
                "/api/shorten/compat",
                params={"api": site["our_api_key"], "url": "not-a-url", "format": "json"},
            )
            text_response = await client.get(
                "/api/shorten/compat",
                params={"api": site["our_api_key"], "url": "not-a-url", "format": "text"},
            )
        assert response.status_code == 200
        assert response.json() == {
            "status": "error",
            "message": "Invalid url — must be an absolute http(s) link",
        }
        assert text_response.status_code == 200 and text_response.text == ""
        assert STATE["provider_calls"] == []

        logs = [doc async for doc in db.col(db.CALL_LOGS).find({})]
        assert len(logs) == 2 and all(doc["status"] == "failed" for doc in logs)
        site_after = await db.get_shortener(USER_ID, site["our_api_key"])
        assert site_after["total_calls"] == 2 and site_after["successful_calls"] == 0

    run(scenario)


def test_compat_provider_down_is_a_family_error():
    async def scenario():
        await fresh()
        site = await add_site()
        STATE["provider"] = "http500"
        async with await api_client() as client:
            response = await client.get(
                "/api/shorten/compat",
                params={"api": site["our_api_key"], "url": "https://example.com/x"},
            )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "error" and body["message"]
        logs = [doc async for doc in db.col(db.CALL_LOGS).find({})]
        assert logs[0]["status"] == "failed"

    run(scenario)


def test_compat_worker_down_never_returns_a_link():
    async def scenario():
        await fresh()
        site = await add_site()
        STATE["worker"] = "down"
        async with await api_client() as client:
            response = await client.get(
                "/api/shorten/compat",
                params={"api": site["our_api_key"], "url": "https://example.com/x"},
            )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "error"
        assert "shortenedUrl" not in body
        assert STATE["provider_calls"] == []
        logs = [doc async for doc in db.col(db.CALL_LOGS).find({})]
        assert logs[0]["status"] == "failed"

    run(scenario)


def test_get_api_shorten_alias_and_format_defaulting():
    async def scenario():
        await fresh()
        site = await add_site()
        async with await api_client() as client:
            # AD-FILE-SHARE's stored base is exactly /api/shorten; it sends format=text.
            text = await client.get(
                "/api/shorten",
                params={"api": site["our_api_key"], "url": "https://example.com/self-test", "format": "text"},
            )
            no_format = await client.get(
                "/api/shorten", params={"api": site["our_api_key"], "url": "https://example.com/a"}
            )
            odd_format = await client.get(
                "/api/shorten",
                params={"api": site["our_api_key"], "url": "https://example.com/b", "format": "xml"},
            )
        assert text.status_code == 200 and text.text == "https://worker.test/Ab12Cd34"
        assert no_format.status_code == 200 and no_format.json()["status"] == "success"
        assert odd_format.status_code == 200 and odd_format.json()["shortenedUrl"]

    run(scenario)


def test_post_still_works_unchanged():
    async def scenario():
        await fresh()
        site = await add_site()
        async with await api_client() as client:
            response = await client.post(
                "/api/shorten",
                headers={"X-API-Key": site["our_api_key"]},
                json={"url": "https://example.com/target"},
            )
            bad = await client.post(
                "/api/shorten", headers={"X-API-Key": "nope"}, json={"url": "https://example.com"}
            )
        assert response.status_code == 200
        assert response.json() == {
            "shortened_url": "https://worker.test/Ab12Cd34",
            "status": "success",
        }
        assert bad.status_code == 401 and bad.json()["code"] == "invalid_key"

    run(scenario)


# ---------------------------------------------------------------------------
# FIX 3 — generic family adapter
# ---------------------------------------------------------------------------


async def drive_unknown_domain(domain: str, key: str):
    ctx = make_context()
    state = await handlers.add_start(make_update(data="add:new"), ctx)
    assert state == handlers.ADD_DOMAIN
    state = await handlers.add_domain(make_update(text=domain), ctx)
    assert state == handlers.ADD_KEY  # no provider menu any more
    state = await handlers.add_key(make_update(text=key), ctx)
    return state, ctx


def test_generic_probe_success_saves_the_site():
    async def scenario():
        await fresh()
        state, ctx = await drive_unknown_domain("vplink.in", "real-key")

        assert state == handlers.ConversationHandler.END
        sites = await db.list_shorteners(USER_ID)
        assert len(sites) == 1
        site = sites[0]
        assert site["provider_id"] == "generic"
        assert site["shortener_name"] == "Generic (Family API)"
        assert site["shortener_domain"] == "vplink.in"
        assert decrypt_secret(site["shortener_api_key"]) == "real-key"

        call = STATE["provider_calls"][0]
        assert call["host"] == "vplink.in"
        assert "api=real-key" in call["url"] and "format=json" in call["url"]
        assert "SITE CONNECTED" in ctx.bot.all_text()
        assert "Generic (Family API)" in ctx.bot.all_text()

    run(scenario)


def test_generic_probe_family_error_shows_the_provider_message_and_saves_nothing():
    async def scenario():
        await fresh()
        STATE["provider"] = "error_payload"
        state, ctx = await drive_unknown_domain("vplink.in", "bad-key")

        assert state == handlers.ADD_KEY
        assert await db.list_shorteners(USER_ID) == []
        text = ctx.bot.last_text()
        assert "COULD NOT VERIFY THIS DOMAIN" in text
        assert "Invalid API token" in text
        assert "Nothing was saved" in text

    run(scenario)


def test_generic_probe_not_family_html_is_rejected():
    async def scenario():
        await fresh()
        STATE["provider"] = "html"
        state, ctx = await drive_unknown_domain("not-a-shortener.example", "key")

        assert state == handlers.ADD_KEY
        assert await db.list_shorteners(USER_ID) == []
        text = ctx.bot.last_text()
        assert "COULD NOT VERIFY THIS DOMAIN" in text
        assert "standard shortener API format" in text

    run(scenario)


def test_generic_probe_unreachable_is_rejected():
    async def scenario():
        await fresh()
        STATE["provider"] = "timeout"
        state, ctx = await drive_unknown_domain("slow.example", "key")

        assert state == handlers.ADD_KEY
        assert await db.list_shorteners(USER_ID) == []
        assert "standard shortener API format" in ctx.bot.last_text()

    run(scenario)


def test_generic_probe_classification_matrix():
    async def scenario():
        await fresh()
        outcome = await probe("vplink.in", "k", "https://example.com/x")
        assert outcome.status == "success" and outcome.link

        STATE["provider"] = "error_payload"
        outcome = await probe("vplink.in", "k", "https://example.com/x")
        assert outcome.status == "family_error"
        assert "Invalid API token" in (outcome.message or "")

        STATE["provider"] = "html"
        assert (await probe("vplink.in", "k", "https://example.com/x")).status == "not_family"

        STATE["provider"] = "connect_error"
        assert (await probe("vplink.in", "k", "https://example.com/x")).status == "unreachable"

    run(scenario)


def test_named_adapters_still_win_detection_and_generic_is_not_in_the_picker():
    async def scenario():
        await fresh()
        assert detect_provider("arolinks.com") == "arolinks"
        assert detect_provider("gplinks.in") == "gplinks"
        assert detect_provider("atglinks.com") == "atlinks"
        assert detect_provider("brand-new.xyz") is None

        names = [name for name, _label in provider_choices()]
        assert "generic" not in names
        assert names[0] == "arolinks"
        assert PROVIDER_ORDER.index("arolinks") < PROVIDER_ORDER.index("liteshort")
        assert get_provider(GENERIC).label == "Generic (Family API)"
        assert get_provider(GENERIC).fallback is True

    run(scenario)


def test_generic_labelled_site_renders_cleanly():
    async def scenario():
        await fresh()
        await drive_unknown_domain("vplink.in", "key")
        site = (await db.list_shorteners(USER_ID))[0]

        sites_text, sites_kb = ui.sites_list([site])
        assert "Generic (Family API)" in sites_text
        assert any("Generic (Family API)" in label for label in button_labels(sites_kb))

        dev_text, _dev_kb = ui.developer_api(site)
        assert "Generic (Family API)" in dev_text

    run(scenario)


# ---------------------------------------------------------------------------
# SECRET_KEY forgiveness
# ---------------------------------------------------------------------------


def test_passphrase_secret_key_encrypts_and_decrypts(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "my long but very ordinary passphrase")
    ciphertext = encrypt_secret("shortener-key")
    assert ciphertext != "shortener-key"
    assert decrypt_secret(ciphertext) == "shortener-key"
    # The derived key is deterministic, so a second process reads the same row.
    assert derive_fernet_key("my long but very ordinary passphrase") == derive_fernet_key(
        "my long but very ordinary passphrase"
    )


def test_valid_fernet_key_is_used_unchanged(monkeypatch):
    fernet_key = Fernet.generate_key().decode()
    monkeypatch.setenv("SECRET_KEY", fernet_key)
    ciphertext = encrypt_secret("legacy-key")
    raw = Fernet(fernet_key.encode())
    assert raw.decrypt(ciphertext.encode()).decode() == "legacy-key"  # written with the raw key
    assert decrypt_secret(ciphertext) == "legacy-key"


def test_decrypt_tries_raw_then_derived(monkeypatch):
    fernet_key = Fernet.generate_key().decode()
    monkeypatch.setenv("SECRET_KEY", fernet_key)
    derived_ct = Fernet(derive_fernet_key(fernet_key)).encrypt(b"written-with-derived").decode()
    assert decrypt_secret(derived_ct) == "written-with-derived"


def test_corrupt_ciphertext_raises_documented_error(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "another passphrase")
    with pytest.raises(RuntimeError) as excinfo:
        decrypt_secret("not-a-fernet-token")
    assert "cannot be decrypted" in str(excinfo.value)


def test_secret_key_is_never_logged(monkeypatch, caplog):
    monkeypatch.setenv("SECRET_KEY", "super-secret-passphrase-value")
    utils._derived_warned = False
    with caplog.at_level(logging.INFO, logger="avbypass"):
        mode = utils.log_secret_key_status()
        encrypt_secret("payload")
        decrypt_secret(encrypt_secret("payload"))
    assert mode == "derived"
    assert "derived a Fernet key" in caplog.text
    assert "super-secret-passphrase-value" not in caplog.text


# ---------------------------------------------------------------------------
# FIX 1 — health
# ---------------------------------------------------------------------------


def test_health_get_and_head(monkeypatch):
    async def scenario():
        await fresh()
        monkeypatch.setattr(main, "_health_self_test_logged", False)
        async with await api_client() as client:
            first = await client.get("/health")
            head = await client.head("/health")
            root_head = await client.head("/")
            await asyncio.sleep(1.05)
            second = await client.get("/health")

        assert first.status_code == 200
        body = first.json()
        for key in ("service", "status", "version", "uptime_s", "db", "bot", "time"):
            assert key in body
        assert body["status"] == "ok" and body["db"] == "ok"
        assert body["bot"] in ("ok", "starting", "error")
        assert isinstance(body["uptime_s"], int)
        assert second.json()["uptime_s"] > body["uptime_s"]

        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["content-type"].startswith("application/json")
        assert root_head.status_code == 200  # HEAD / used to answer 405

    run(scenario)


def test_health_reports_error_when_mongo_is_down(monkeypatch):
    async def scenario():
        await fresh()

        async def broken_ping():
            raise RuntimeError("mongo down")

        monkeypatch.setattr(db, "ping", broken_ping)
        async with await api_client() as client:
            response = await client.get("/health")
            head = await client.head("/health")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "error" and body["db"] == "error"
        assert body["database"] == "unreachable"
        assert head.status_code == 503 and head.content == b""

    run(scenario)


def test_health_self_test_logs_once(monkeypatch, caplog):
    async def scenario():
        await fresh()
        monkeypatch.setattr(main, "_health_self_test_logged", False)
        with caplog.at_level(logging.INFO, logger="avbypass"):
            async with await api_client() as client:
                await client.get("/health")
                await client.get("/health")
        assert caplog.text.count("health self-test ok") == 1

    run(scenario)


# ---------------------------------------------------------------------------
# Startup must survive Telegram being unreachable
# ---------------------------------------------------------------------------


class StubApplication:
    def __init__(self, failures: int):
        self.failures = failures
        self.running = False
        self._initialized = False
        self.initialize_calls = 0
        self.start_calls = 0

    async def initialize(self):
        self.initialize_calls += 1
        if self.initialize_calls <= self.failures:
            raise TimedOut("telegram did not answer")
        self._initialized = True

    async def start(self):
        self.start_calls += 1
        self.running = True


def test_bot_start_retries_then_succeeds():
    async def scenario():
        sleeps: list[float] = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        app = StubApplication(failures=3)
        ok = await bot_module.start_application_with_retry(app, sleep=fake_sleep)
        assert ok is True
        assert app.initialize_calls == 4  # three TimedOut attempts, then success
        assert app.start_calls == 1
        assert sleeps == [1.0, 2.0, 4.0]

    run(scenario)


def test_bot_start_gives_up_without_raising():
    async def scenario():
        sleeps: list[float] = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        app = StubApplication(failures=99)
        ok = await bot_module.start_application_with_retry(app, attempts=5, sleep=fake_sleep)
        assert ok is False
        assert app.initialize_calls == 5
        assert app.start_calls == 0
        assert len(sleeps) == 4

    run(scenario)


def test_app_still_starts_when_the_bot_never_starts(monkeypatch):
    async def scenario():
        await fresh()
        stub = StubApplication(failures=99)

        async def noop_init():
            return None

        async def noop_close():
            return None

        async def never(_application):
            return False

        async def bad_webhook(_application):
            raise RuntimeError("telegram down")

        monkeypatch.setattr(db, "init", noop_init)
        monkeypatch.setattr(db, "close", noop_close)
        monkeypatch.setattr(main, "build_application", lambda: stub)
        monkeypatch.setattr(main, "start_application_with_retry", never)
        monkeypatch.setattr(main, "set_webhook", bad_webhook)

        async with main.lifespan(main.app):
            assert main.app.state.bot_status == "error"
            assert main.app.state.bot_retry is not None

        assert main.app.state.bot_retry is not None and main.app.state.bot_retry.cancelled()

    run(scenario)


# ---------------------------------------------------------------------------
# editMessageText helper
# ---------------------------------------------------------------------------


class EditBot(FakeBot):
    def __init__(self, error):
        super().__init__()
        self.error = error

    async def edit_message_text(self, *args, **kwargs):
        raise self.error


def test_edit_ignores_not_modified_and_falls_back_otherwise():
    async def scenario():
        update = make_update(data="m:home")
        context = SimpleNamespace(bot=EditBot(BadRequest("Message is not modified")), user_data={})
        assert await handlers.edit(update, context, "same screen") is None
        assert context.bot.sent == []  # nothing new is sent

        context = SimpleNamespace(bot=EditBot(BadRequest("Message is too long")), user_data={})
        await handlers.edit(update, context, "a fresh screen")
        assert len(context.bot.sent) == 1
        assert context.bot.sent[0].text == "a fresh screen"

    run(scenario)


# ---------------------------------------------------------------------------
# Developer API screen
# ---------------------------------------------------------------------------


def test_developer_api_shows_the_compat_url_and_the_post_alternative():
    site = {
        "shortener_name": "Arolinks",
        "shortener_domain": "arolinks.com",
        "our_api_key": "av_botz_testkey",
        "our_web_url": "https://bot.test/api/shorten",
    }
    text, keyboard = ui.developer_api(site)
    assert "https://bot.test/api/shorten/compat" in text
    assert "https://bot.test/api/shorten" in text.replace("/compat", "")
    assert "POST ALTERNATIVE" in text
    assert "X-API-Key" in text
    assert "GET" in text
    labels = button_labels(keyboard)
    assert "📊 Usage" in labels and "📖 Docs" in labels and "⬅️ Back" in labels
