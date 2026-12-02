"""End-to-end test-suite for AV Bypass Bot.

Run from the project root:

    python -m pytest tests/test_all.py -v

No network, no real Telegram, no real Mongo: mongomock-motor backs the database,
httpx.MockTransport stands in for every provider and for the Worker, and PTB
handlers are driven with plain stub objects while a fake bot records replies.
"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from mongomock_motor import AsyncMongoMockClient
from pymongo.errors import DuplicateKeyError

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

import db  # noqa: E402
import admin  # noqa: E402
import handlers  # noqa: E402
import main  # noqa: E402
import ui  # noqa: E402
import utils  # noqa: E402
from shortener import (  # noqa: E402
    PROVIDER_ORDER,
    ShortenerError,
    detect_provider,
    get_provider,
    shorten,
)
from utils import decrypt_secret, mask_secret, normalize_domain  # noqa: E402
from worker_client import WorkerClient, WorkerError  # noqa: E402

USER_ID = 424242
OWNER = 9001
OTHER = 777001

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


def make_update(*, user_id=USER_ID, text=None, data=None, chat_type="private", username="alice", full_name="Alice A"):
    chat = SimpleNamespace(id=user_id, type=chat_type)
    user = SimpleNamespace(id=user_id, username=username, full_name=full_name, first_name=full_name)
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


def button_labels(markup) -> list[str]:
    if markup is None:
        return []
    return [button.text for row in markup.inline_keyboard for button in row]


def make_context(*, args=None, user_data=None):
    return SimpleNamespace(bot=FakeBot(), user_data={} if user_data is None else user_data, args=args or [], error=None)


# ---------------------------------------------------------------------------
# Fake provider + fake Worker (httpx.MockTransport)
# ---------------------------------------------------------------------------

STATE: dict = {}


def reset_state() -> None:
    STATE.clear()
    STATE.update(
        {
            "provider": "ok",
            "worker": "ok",
            "provider_calls": [],
            "worker_calls": [],
            "worker_headers": [],
            "public_slug": "Ab12Cd34",
        }
    )


def _json(payload, status=200):
    return httpx.Response(status, json=payload, headers={"content-type": "application/json"})


def transport_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if host == "worker.test":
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
        return httpx.Response(200, text="<!doctype html><html>nope</html>", headers={"content-type": "text/html"})
    if behaviour == "text":
        return httpx.Response(200, text=f"https://{request.url.host}/txt99", headers={"content-type": "text/plain"})
    if behaviour == "liteshort_ok":
        return _json({"success": True, "result": f"https://{request.url.host}/lite1"})
    if behaviour == "liteshort_bad":
        return _json({"success": False, "message": "BaiscAuth failed"})
    return _json({"status": "success", "shortenedUrl": f"https://{request.url.host}/abc123"})


def worker_handler(request: httpx.Request) -> httpx.Response:
    STATE["worker_calls"].append({"path": request.url.path, "body": _body(request)})
    STATE["worker_headers"].append(dict(request.headers))
    behaviour = STATE["worker"]
    if behaviour == "down":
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
        if behaviour == "protect_down":
            raise httpx.ConnectError("worker refused", request=request)
        return _json(
            {
                "ok": True,
                "slug": STATE["public_slug"],
                "public_url": f"https://worker.test/{STATE['public_slug']}",
            }
        )
    if request.url.path == "/api/status":
        if behaviour == "status_down":
            raise httpx.ConnectError("worker refused", request=request)
        return _json(
            {
                "ok": True,
                "service": "avbypass-worker",
                "return_policy": "nav_only",
                "min_dwell_seconds": 8,
                "return_no_referer": "allow",
                "turnstile": True,
                "landing_wait_seconds": 15,
                "token_ttl_seconds": 90,
                "grant_ttl_minutes": 60,
                "active_links": 3,
            }
        )
    if request.url.path == "/api/health":
        return _json({"ok": True, "db": "ok"})
    return _json({"ok": False, "error": "not_found"}, 404)


def _body(request: httpx.Request):
    if not request.content:
        return {}
    try:
        return json.loads(request.content)
    except ValueError:
        return {}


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
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app),
        base_url="http://bot.test",
    )


async def add_site(user_id=USER_ID, domain="arolinks.com", key="live-key", provider=None):
    """Add a site the way the bot does, without going through the conversation."""
    provider = provider or detect_provider(domain)
    await db.upsert_user(user_id, f"user{user_id}", f"User {user_id}")
    site = await db.add_shortener(
        user_id=user_id,
        shortener_name=get_provider(provider).label,
        shortener_domain=domain,
        provider_id=provider,
        shortener_api_key_enc=utils.encrypt_secret(key),
        shortener_api_key_hint=mask_secret(key),
        our_web_url="https://bot.test/api/shorten",
    )
    return site


async def drive_add_flow(ctx, domain, key, *, provider=None, user_id=USER_ID):
    """Walk the real conversation handlers: domain -> (picker) -> key -> save."""
    start = make_update(user_id=user_id, data="add:new")
    state = await handlers.add_start(start, ctx)
    assert state == handlers.ADD_DOMAIN

    domain_update = make_update(user_id=user_id, text=domain)
    state = await handlers.add_domain(domain_update, ctx)

    if state == handlers.ADD_PROVIDER:
        picked = make_update(user_id=user_id, data=f"add:provider:{provider}")
        state = await handlers.add_provider(picked, ctx)

    if state == handlers.ADD_KEY:
        key_update = make_update(user_id=user_id, text=key)
        state = await handlers.add_key(key_update, ctx)

    return state, ctx


def run(coro_fn):
    """Run one async scenario in a fresh loop."""
    return asyncio.run(coro_fn())


# ---------------------------------------------------------------------------
# 1 · Registration and dashboard
# ---------------------------------------------------------------------------


def test_start_registers_user_and_shows_welcome():
    async def scenario():
        await fresh()
        ctx = make_context()
        update = make_update()
        await handlers.start(update, ctx)

        user = await db.get_user(USER_ID)
        assert user is not None and user["username"] == "alice"
        assert await db.count_users() == 1
        text = ctx.bot.sent[-1].text
        assert "AV BYPASS" in text and "Welcome aboard" in text
        assert "No sites yet" in text
        buttons = [
            button.text
            for row in ctx.bot.sent[-1].reply_markup.inline_keyboard
            for button in row
        ]
        assert buttons[:2] == ["🌐 Sites", "📊 Statistics"]
        assert "🏠 Home" in buttons

        # A second /start does not duplicate the user and greets as returning.
        await handlers.start(make_update(), ctx)
        assert await db.count_users() == 1
        assert "Welcome back" in ctx.bot.sent[-1].text

    run(scenario)


def test_start_refuses_group_chat():
    async def scenario():
        await fresh()
        ctx = make_context()
        await handlers.start(make_update(chat_type="group"), ctx)
        assert "PRIVATE CHAT ONLY" in ctx.bot.sent[-1].text
        assert await db.count_users() == 0

    run(scenario)


# ---------------------------------------------------------------------------
# 2 · Add-shortener flow
# ---------------------------------------------------------------------------


def test_add_shortener_success_path():
    async def scenario():
        await fresh()
        ctx = make_context()
        state, ctx = await drive_add_flow(ctx, "arolinks.com", "super-secret-key")

        assert state == handlers.ConversationHandler.END
        sites = await db.list_shorteners(USER_ID)
        assert len(sites) == 1
        site = sites[0]
        assert site["shortener_name"] == "Arolinks"
        assert site["provider_id"] == "arolinks"
        assert site["shortener_domain"] == "arolinks.com"
        assert site["verified"] is True
        assert site["our_api_key"].startswith("av_botz_")
        assert site["our_web_url"] == "https://bot.test/api/shorten"
        assert site["shortener_api_key"] != "super-secret-key"
        assert decrypt_secret(site["shortener_api_key"]) == "super-secret-key"
        assert site["shortener_api_key_hint"] != "super-secret-key"

        # The provider was really called with the entered key and a random probe URL.
        call = STATE["provider_calls"][0]
        assert call["host"] == "arolinks.com"
        assert call["method"] == "GET"
        assert "api=super-secret-key" in call["url"]
        assert "format=json" in call["url"]
        assert "av-check-" in call["url"]

        joined = ctx.bot.all_text()
        assert "Validating your credentials" in joined
        assert "SITE CONNECTED" in joined
        assert site["our_api_key"] in joined
        assert "super-secret-key" not in joined  # the raw key is never echoed back

    run(scenario)


def test_add_shortener_failure_invalid_key():
    async def scenario():
        await fresh()
        STATE["provider"] = "error_payload"
        ctx = make_context()
        state, ctx = await drive_add_flow(ctx, "arolinks.com", "wrong-key")

        assert state == handlers.ADD_KEY  # stays in the flow for a retry
        assert await db.list_shorteners(USER_ID) == []
        text = ctx.bot.last_text()
        assert "COULD NOT CONNECT" in text
        assert "Invalid API token" in text
        assert "Nothing was saved" in text

    run(scenario)


def test_add_shortener_duplicate_domain_is_refused():
    async def scenario():
        await fresh()
        ctx = make_context()
        await drive_add_flow(ctx, "arolinks.com", "key-one")

        second = make_context()
        state = await handlers.add_start(make_update(data="add:new"), second)
        assert state == handlers.ADD_DOMAIN
        state = await handlers.add_domain(make_update(text="https://www.arolinks.com/"), second)

        assert state == handlers.ConversationHandler.END
        assert len(await db.list_shorteners(USER_ID)) == 1
        assert "ALREADY ADDED" in second.bot.last_text()

    run(scenario)


def test_cancel_mid_flow_saves_nothing():
    async def scenario():
        await fresh()
        ctx = make_context()
        await handlers.add_start(make_update(data="add:new"), ctx)
        await handlers.add_domain(make_update(text="gplinks.com"), ctx)
        state = await handlers.add_cancel(make_update(data="add:cancel"), ctx)

        assert state == handlers.ConversationHandler.END
        assert await db.list_shorteners(USER_ID) == []
        assert "Cancelled" in ctx.bot.last_text()
        assert ctx.user_data.get("add_domain") is None

        # /cancel outside a flow is harmless.
        await handlers.cancel_command(make_update(), ctx)
        assert "Cancelled" in ctx.bot.last_text()

    run(scenario)


def test_add_flow_asks_for_provider_when_unknown_domain():
    async def scenario():
        await fresh()
        ctx = make_context()
        state = await handlers.add_start(make_update(data="add:new"), ctx)
        state = await handlers.add_domain(make_update(text="brand-new-short.xyz"), ctx)

        # v2: an unknown domain is verified by the Generic (Family API) probe, so
        # the key is asked for first — no provider menu up front.
        assert state == handlers.ADD_KEY
        text = ctx.bot.sent[-1].text
        assert "API KEY" in text
        assert "Generic (Family API)" in text

        # "Choose provider" is still available as a deliberate override.
        state = await handlers.add_choose_provider(make_update(data="add:providers"), ctx)
        assert state == handlers.ADD_PROVIDER
        screen = ctx.bot.edits[-1] if ctx.bot.edits else ctx.bot.sent[-1]
        labels = [button.text for row in screen.reply_markup.inline_keyboard for button in row]
        for name in PROVIDER_ORDER:
            assert get_provider(name).label in labels
        assert "Generic (Family API)" not in labels

        # Picking a provider continues the same flow.
        state = await handlers.add_provider(make_update(data="add:provider:mdiskshort"), ctx)
        assert state == handlers.ADD_KEY
        assert "Mdiskshort" in ctx.bot.last_text()

    run(scenario)


def test_unsupported_provider_is_clean_and_not_saved():
    async def scenario():
        await fresh()
        with pytest.raises(ShortenerError) as excinfo:
            await shorten("bitly", "bit.ly", "key", "https://example.com")
        assert excinfo.value.kind == "unsupported"
        assert "not supported" in excinfo.value.message
        assert await db.list_shorteners(USER_ID) == []

        # An unknown domain is never silently invented into a provider.
        assert detect_provider("bit.ly") is None
        assert detect_provider("some-random.xyz") is None

    run(scenario)


def test_add_shortener_invalid_domain_reprompts():
    async def scenario():
        await fresh()
        ctx = make_context()
        await handlers.add_start(make_update(data="add:new"), ctx)
        state = await handlers.add_domain(make_update(text="not a domain at all"), ctx)
        assert state == handlers.ADD_DOMAIN
        assert "not a domain" in ctx.bot.sent[-1].text
        assert await db.list_shorteners(USER_ID) == []

    run(scenario)


def test_multiple_shorteners_per_user():
    async def scenario():
        await fresh()
        first = make_context()
        await drive_add_flow(first, "arolinks.com", "key-a")
        second = make_context()
        await drive_add_flow(second, "gplinks.com", "key-b")

        sites = await db.list_shorteners(USER_ID)
        assert [site["shortener_domain"] for site in sites] == ["arolinks.com", "gplinks.com"]
        keys = {site["our_api_key"] for site in sites}
        assert len(keys) == 2  # unique per site
        assert all(key.startswith("av_botz_") for key in keys)

    run(scenario)


def test_duplicate_api_key_is_impossible():
    async def scenario():
        await fresh()
        site = await add_site()
        with pytest.raises(DuplicateKeyError):
            await db.col(db.SHORTENERS).insert_one(
                {
                    "user_id": 999,
                    "shortener_domain": "other.com",
                    "our_api_key": site["our_api_key"],
                }
            )
        with pytest.raises(db.AlreadyExists):
            await add_site()

    run(scenario)


# ---------------------------------------------------------------------------
# 3 · Screens
# ---------------------------------------------------------------------------


def test_developer_api_view_shows_the_right_credentials_per_site():
    async def scenario():
        await fresh()
        first = make_context()
        await drive_add_flow(first, "arolinks.com", "key-a")
        second = make_context()
        await drive_add_flow(second, "gplinks.com", "key-b")
        sites = await db.list_shorteners(USER_ID)

        for site in sites:
            ctx = make_context()
            await handlers.sites_callback(make_update(data=f"s:open:{site['our_api_key']}"), ctx)
            text = ctx.bot.last_text()
            assert "DEVELOPER API" in text
            assert site["shortener_name"] in text
            assert site["our_api_key"] in text
            assert "https://bot.test/api/shorten" in text
            buttons = [
                button.text
                for row in ctx.bot.edits[-1].reply_markup.inline_keyboard
                for button in row
            ]
            assert buttons == ["📊 Usage", "📖 Docs", "🗑️ Remove Site", "⬅️ Back"]

    run(scenario)


def test_developer_api_unknown_key_falls_back_to_sites_list():
    async def scenario():
        await fresh()
        ctx = make_context()
        await handlers.sites_callback(make_update(data="s:open:av_botz_missing"), ctx)
        assert "YOUR SITES" in ctx.bot.last_text()
        assert "No sites yet" in ctx.bot.last_text()

    run(scenario)


def test_empty_states_everywhere():
    async def scenario():
        await fresh()
        sites_text, _ = ui.sites_list([])
        assert "No sites yet" in sites_text and "Add Shortener" in str(_)
        stats_text, _ = ui.statistics([], 0, None)
        assert "Nothing to measure yet" in stats_text
        logs_text, _ = ui.logs_page([], 1, 1, 0, {})
        assert "No calls logged yet" in logs_text
        history_text, _ = ui.history_page([], 1, 1, 0)
        assert "No links yet" in history_text

    run(scenario)


def test_settings_persist_and_cycle_provider():
    async def scenario():
        await fresh()
        ctx = make_context()
        await handlers.settings_callback(make_update(data="set:notifications"), ctx)
        prefs = await db.get_user_settings(USER_ID)
        assert prefs["notifications"] is False
        assert any("Notifications: Off" in label for label in button_labels(ctx.bot.edits[-1].reply_markup))

        await handlers.settings_callback(make_update(data="set:provider"), ctx)
        prefs = await db.get_user_settings(USER_ID)
        assert prefs["default_provider"] == PROVIDER_ORDER[0]
        assert any("Provider:" in label for label in button_labels(ctx.bot.edits[-1].reply_markup))

        # Stored in Mongo, not just memory.
        doc = await db.col(db.SETTINGS).find_one({"key": f"user:{USER_ID}"})
        assert doc["value"]["notifications"] is False

    run(scenario)


def test_security_screen_from_live_worker_and_fallback():
    async def scenario():
        await fresh()
        ctx = make_context()
        await handlers.show_security(make_update(data="m:security"), ctx)
        text = ctx.bot.last_text()
        assert "SECURITY" in text and "Navigation only" in text
        assert "8s" in text

        STATE["worker"] = "down"
        ctx2 = make_context()
        await handlers.show_security(make_update(data="m:security"), ctx2)
        assert "unreachable" in ctx2.bot.last_text()

    run(scenario)


def test_statistics_shows_real_data():
    async def scenario():
        await fresh()
        site = await add_site()
        await db.bump_counters(site["our_api_key"], True)
        await db.bump_counters(site["our_api_key"], True)
        await db.bump_counters(site["our_api_key"], False)
        await db.log_call(
            our_api_key=site["our_api_key"],
            user_id=USER_ID,
            original_url="https://example.com",
            shortened_url="https://worker.test/x",
            status="success",
        )

        ctx = make_context()
        await handlers.show_statistics(make_update(data="m:stats"), ctx, 0)
        text = ctx.bot.last_text()
        assert "STATISTICS" in text
        assert "Arolinks" in text
        assert "3" in text  # total calls
        assert "66.7%" in text  # success rate
        assert "LAST ACTIVITY" in text

    run(scenario)


def test_history_and_logs_pagination_bounds():
    async def scenario():
        await fresh()
        site = await add_site()
        for index in range(20):
            await db.log_call(
                our_api_key=site["our_api_key"],
                user_id=USER_ID,
                original_url=f"https://example.com/p{index}",
                shortened_url=f"https://worker.test/s{index}",
                status="success" if index % 2 == 0 else "failed",
                error_message=None if index % 2 == 0 else "boom",
            )

        ctx = make_context()
        await handlers.show_history(make_update(data="h:page:1"), ctx, 1)
        text = ctx.bot.last_text()
        assert "Page 1/2" in text
        assert text.count("↩️") == ui.PAGE_SIZE

        await handlers.show_history(make_update(data="h:page:2"), ctx, 2)
        assert "Page 2/2" in ctx.bot.last_text()

        # Out-of-range pages clamp instead of exploding.
        await handlers.show_history(make_update(data="h:page:99"), ctx, 99)
        assert "Page 2/2" in ctx.bot.last_text()
        await handlers.show_history(make_update(data="h:page:0"), ctx, 0)
        assert "Page 1/2" in ctx.bot.last_text()

        await handlers.show_logs(make_update(data="l:page:1"), ctx, 1)
        logs_text = ctx.bot.last_text()
        assert "CALL LOGS" in logs_text and "Page 1/3" in logs_text
        assert logs_text.count("✅") + logs_text.count("❌") == ui.PAGE_SIZE

        # History only lists successes: 10 of the 20 rows.
        history_total = await db.col(db.CALL_LOGS).count_documents({"user_id": USER_ID, "status": "success"})
        assert history_total == 10

    run(scenario)


def test_unknown_text_and_bad_page_numbers():
    async def scenario():
        await fresh()
        ctx = make_context()
        await handlers.unknown_text(make_update(text="hello?"), ctx)
        assert "did not catch that" in ctx.bot.last_text()

        await handlers.history_callback(make_update(data="h:page:oops"), ctx)
        assert "HISTORY" in ctx.bot.last_text()

    run(scenario)

# ---------------------------------------------------------------------------
# 4 · /api/shorten
# ---------------------------------------------------------------------------


def test_api_shorten_success_pipeline():
    async def scenario():
        await fresh()
        site = await add_site()
        async with await api_client() as client:
            response = await client.post(
                "/api/shorten",
                headers={"X-API-Key": site["our_api_key"]},
                json={"url": "https://example.com/target"},
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "success"
        assert body["shortened_url"] == "https://worker.test/Ab12Cd34"

        grant_calls = [c for c in STATE["worker_calls"] if c["path"] == "/api/grant"]
        protect_calls = [c for c in STATE["worker_calls"] if c["path"] == "/api/protect"]
        assert grant_calls[0]["body"]["final_url"] == "https://example.com/target"
        assert grant_calls[0]["body"]["ref_hosts"] == ["arolinks.com"]
        assert protect_calls[0]["body"]["destination"] == "https://arolinks.com/abc123"
        assert protect_calls[0]["body"]["grant_slug"] == "grant00000000001"

        # The provider received the Worker's return URL, not the raw destination.
        provider_url = STATE["provider_calls"][0]["url"]
        assert "finish2" in provider_url.replace("%3F", "?").replace("%3D", "=")
        assert STATE["worker_headers"][0]["x-shared-secret"] == "shared-secret"

        site_after = await db.get_shortener(USER_ID, site["our_api_key"])
        assert site_after["total_calls"] == 1
        assert site_after["successful_calls"] == 1

        log_doc = await db.col(db.CALL_LOGS).find_one({"our_api_key": site["our_api_key"]})
        assert log_doc["status"] == "success"
        assert log_doc["shortened_url"] == "https://worker.test/Ab12Cd34"
        assert log_doc["error_message"] is None

    run(scenario)


def test_api_shorten_rejects_bad_keys():
    async def scenario():
        await fresh()
        site = await add_site()
        async with await api_client() as client:
            missing = await client.post("/api/shorten", json={"url": "https://example.com"})
            wrong = await client.post(
                "/api/shorten", headers={"X-API-Key": "av_botz_wrong"}, json={"url": "https://example.com"}
            )
            near_miss = await client.post(
                "/api/shorten",
                headers={"X-API-Key": site["our_api_key"][:-1] + "X"},
                json={"url": "https://example.com"},
            )
        assert missing.status_code == 401 and missing.json()["code"] == "missing_key"
        assert wrong.status_code == 401 and wrong.json()["code"] == "invalid_key"
        assert near_miss.status_code == 401
        assert await db.calls_total() == 0  # nothing is logged for an unknown key
        assert STATE["provider_calls"] == []

    run(scenario)


def test_api_shorten_rejects_bad_url():
    async def scenario():
        await fresh()
        site = await add_site()
        async with await api_client() as client:
            bad = await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": "not-a-url"}
            )
            empty = await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": ""}
            )
            missing = await client.post("/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={})
            ftp = await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": "ftp://example.com/x"}
            )
        assert bad.status_code == 400 and bad.json()["code"] == "invalid_url"
        assert empty.status_code == 400
        assert missing.status_code == 400
        assert ftp.status_code == 400

        logs = [doc async for doc in db.col(db.CALL_LOGS).find({})]
        assert len(logs) == 2  # bad + ftp are logged; pydantic rejections never reach the handler
        assert all(doc["status"] == "failed" for doc in logs)
        assert STATE["provider_calls"] == []

    run(scenario)


def test_api_shorten_provider_down_is_logged_and_clean():
    async def scenario():
        await fresh()
        site = await add_site()
        STATE["provider"] = "http500"
        async with await api_client() as client:
            response = await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": "https://example.com/x"}
            )
        assert response.status_code == 502
        body = response.json()
        assert body["status"] == "failed" and body["code"] == "provider_error"
        assert "502" in body["error"] or "HTTP" in body["error"]

        log_doc = await db.col(db.CALL_LOGS).find_one({"our_api_key": site["our_api_key"]})
        assert log_doc["status"] == "failed"
        assert "HTTP 500" in log_doc["error_message"]
        site_after = await db.get_shortener(USER_ID, site["our_api_key"])
        assert site_after["total_calls"] == 1 and site_after["successful_calls"] == 0

    run(scenario)


def test_api_shorten_provider_timeout():
    async def scenario():
        await fresh()
        site = await add_site()
        STATE["provider"] = "timeout"
        async with await api_client() as client:
            response = await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": "https://example.com/x"}
            )
        assert response.status_code == 502
        assert "did not answer in time" in response.json()["error"]

    run(scenario)


def test_api_shorten_worker_down_never_returns_unprotected_link():
    async def scenario():
        await fresh()
        site = await add_site()
        STATE["worker"] = "down"
        async with await api_client() as client:
            response = await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": "https://example.com/x"}
            )
        assert response.status_code == 502
        body = response.json()
        assert body["code"] == "worker_unavailable"
        assert "shortened_url" not in body
        assert STATE["provider_calls"] == []  # the provider is never called without a grant

        log_doc = await db.col(db.CALL_LOGS).find_one({"our_api_key": site["our_api_key"]})
        assert log_doc["status"] == "failed"
        assert "Protection layer unavailable" in log_doc["error_message"]

    run(scenario)


def test_api_shorten_worker_protect_failure():
    async def scenario():
        await fresh()
        site = await add_site()
        STATE["worker"] = "protect_down"
        async with await api_client() as client:
            response = await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": "https://example.com/x"}
            )
        assert response.status_code == 502
        assert response.json()["code"] == "worker_unavailable"
        assert len(STATE["provider_calls"]) == 1  # the short link exists but was never handed out
        assert await db.calls_success_total() == 0

    run(scenario)


def test_failed_call_notifies_owner_when_enabled():
    async def scenario():
        await fresh()
        site = await add_site()
        fake_app = SimpleNamespace(bot=FakeBot())
        main.app.state.application = fake_app
        STATE["provider"] = "http500"
        async with await api_client() as client:
            await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": "https://example.com/x"}
            )
        assert len(fake_app.bot.sent) == 1
        assert "A call failed" in fake_app.bot.sent[0].text

        await db.set_user_setting(USER_ID, "notifications", False)
        fake_app.bot.sent.clear()
        async with await api_client() as client:
            await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": "https://example.com/y"}
            )
        assert fake_app.bot.sent == []

    run(scenario)


# ---------------------------------------------------------------------------
# 5 · /health and /webhook
# ---------------------------------------------------------------------------


def test_health_reports_database_status():
    async def scenario():
        await fresh()
        async with await api_client() as client:
            response = await client.get("/health")
        assert response.status_code == 200
        body = response.json()
        assert body["service"] == "avbypass-bot"
        assert body["database"] == "connected"
        assert body["worker_configured"] is True

        original_ping = db.ping

        async def broken_ping():
            raise RuntimeError("mongo down")

        db.ping = broken_ping
        try:
            async with await api_client() as client:
                broken = await client.get("/health")
            assert broken.status_code == 503
            assert broken.json()["database"] == "unreachable"
        finally:
            db.ping = original_ping

    run(scenario)


def test_webhook_secret_and_dispatch():
    async def scenario():
        await fresh()

        class FakeApplication:
            def __init__(self):
                self.updates = []
                self.bot = None

            async def process_update(self, update):
                self.updates.append(update)

        fake = FakeApplication()
        main.app.state.application = fake

        payload = {
            "update_id": 555,
            "message": {
                "message_id": 11,
                "date": 1_800_000_000,
                "chat": {"id": USER_ID, "type": "private"},
                "from": {"id": USER_ID, "is_bot": False, "first_name": "Alice"},
                "text": "/start",
            },
        }

        async with await api_client() as client:
            denied = await client.post("/webhook", json=payload, headers={"X-Telegram-Bot-Api-Secret-Token": "nope"})
            accepted = await client.post(
                "/webhook", json=payload, headers={"X-Telegram-Bot-Api-Secret-Token": "hook-secret"}
            )

        assert denied.status_code == 403
        assert accepted.status_code == 200 and accepted.json() == {"ok": True}
        for _ in range(3):
            await asyncio.sleep(0)
        assert len(fake.updates) == 1
        assert getattr(fake.updates[0], "update_id", None) == 555

    run(scenario)


# ---------------------------------------------------------------------------
# 6 · Admin
# ---------------------------------------------------------------------------


def test_admin_dashboard_owner_only():
    async def scenario():
        await fresh()
        await add_site()

        owner_ctx = make_context()
        await handlers.start(make_update(user_id=OWNER, username="owner"), owner_ctx)
        await handlers.start(make_update(user_id=USER_ID), owner_ctx)

        ctx = make_context()
        await admin.admin_command(make_update(user_id=OWNER), ctx)
        text = ctx.bot.sent[-1].text
        assert "ADMIN" in text and "Users" in text and "Sites" in text

        intruder = make_context()
        await admin.admin_command(make_update(user_id=OTHER), intruder)
        denied = intruder.bot.sent[-1].text
        assert "NOT AVAILABLE" in denied
        assert "Arolinks" not in denied and "arolinks.com" not in denied

        # Group chat from the owner is still refused.
        group = make_context()
        await admin.admin_command(make_update(user_id=OWNER, chat_type="supergroup"), group)
        assert "NOT AVAILABLE" in group.bot.sent[-1].text

    run(scenario)


def test_admin_users_pagination():
    async def scenario():
        await fresh()
        for index in range(12):
            await db.upsert_user(5000 + index, f"user{index}", f"User {index}")
        ctx = make_context()
        await admin.users_command(make_update(user_id=OWNER), ctx)
        text = ctx.bot.last_text()
        assert "USERS" in text and "Page 1/2" in text

        await admin.admin_callback(make_update(user_id=OWNER, data="adm:users:2"), ctx)
        assert "Page 2/2" in ctx.bot.last_text()

        await admin.admin_callback(make_update(user_id=OWNER, data="adm:users:99"), ctx)
        assert "Page 2/2" in ctx.bot.last_text()

        await admin.admin_callback(make_update(user_id=OTHER, data="adm:users:1"), ctx)
        assert "NOT AVAILABLE" in ctx.bot.last_text()

    run(scenario)


def test_admin_usersites_shows_keys():
    async def scenario():
        await fresh()
        site = await add_site()
        ctx = make_context()
        await admin.usersites_command(make_update(user_id=OWNER), SimpleNamespace(**{**vars(ctx), "args": [str(USER_ID)]}))
        text = ctx.bot.sent[-1].text
        assert "USER SITES" in text
        assert site["our_api_key"] in text
        assert "arolinks.com" in text

        missing = make_context()
        await admin.usersites_command(
            make_update(user_id=OWNER), SimpleNamespace(**{**vars(missing), "args": ["123456789"]})
        )
        assert "NO SUCH USER" in missing.bot.sent[-1].text

    run(scenario)


def test_admin_removesite_confirmation_then_deletion():
    async def scenario():
        await fresh()
        site = await add_site()
        ctx = make_context()
        await admin.removesite_command(
            make_update(user_id=OWNER), SimpleNamespace(**{**vars(ctx), "args": [str(USER_ID), site["our_api_key"]]})
        )
        confirm = ctx.bot.sent[-1].text
        assert "REMOVE SITE" in confirm
        assert site["our_api_key"] in confirm
        assert "cannot be undone" in confirm
        assert await db.count_shorteners() == 1  # not deleted yet

        await admin.admin_callback(
            make_update(user_id=OWNER, data=f"adm:rms:{USER_ID}:{site['our_api_key']}"), ctx
        )
        assert await db.count_shorteners() == 0
        assert "DONE" in ctx.bot.last_text()

        # Deleting again is a no-op with a clean message.
        await admin.admin_callback(
            make_update(user_id=OWNER, data=f"adm:rms:{USER_ID}:{site['our_api_key']}"), ctx
        )
        assert "already gone" in ctx.bot.last_text()

    run(scenario)


def test_admin_removeuser_deletes_everything():
    async def scenario():
        await fresh()
        await db.upsert_user(USER_ID, "alice", "Alice A")
        site = await add_site()
        await db.log_call(
            our_api_key=site["our_api_key"],
            user_id=USER_ID,
            original_url="https://example.com",
            shortened_url="https://worker.test/x",
            status="success",
        )
        ctx = make_context()
        await admin.removeuser_command(
            make_update(user_id=OWNER), SimpleNamespace(**{**vars(ctx), "args": [str(USER_ID)]})
        )
        text = ctx.bot.sent[-1].text
        assert "DELETE USER" in text and "1 site" in text

        await admin.admin_callback(make_update(user_id=OWNER, data=f"adm:rmu:{USER_ID}"), ctx)
        assert await db.get_user(USER_ID) is None
        assert await db.count_shorteners() == 0
        assert "DONE" in ctx.bot.last_text()

    run(scenario)


def test_admin_global_stats():
    async def scenario():
        await fresh()
        await db.upsert_user(USER_ID, "alice", "Alice A")
        site = await add_site()
        await db.log_call(
            our_api_key=site["our_api_key"],
            user_id=USER_ID,
            original_url="https://example.com",
            shortened_url="https://worker.test/x",
            status="success",
        )
        ctx = make_context()
        await admin.stats_command(make_update(user_id=OWNER), ctx)
        text = ctx.bot.sent[-1].text
        assert "GLOBAL STATS" in text
        assert "SUCCESS RATE" in text
        assert "100.0%" in text

    run(scenario)


def test_admin_commands_refuse_non_owner_without_data():
    async def scenario():
        await fresh()
        await add_site()
        for command in (
            admin.users_command,
            admin.stats_command,
        ):
            ctx = make_context()
            await command(make_update(user_id=OTHER), ctx)
            assert "NOT AVAILABLE" in ctx.bot.sent[-1].text
            assert ctx.bot.sent[-1].reply_markup is not None

        ctx = make_context()
        await admin.removesite_command(
            make_update(user_id=OTHER), SimpleNamespace(**{**vars(ctx), "args": [str(USER_ID), "av_botz_x"]})
        )
        assert "NOT AVAILABLE" in ctx.bot.sent[-1].text
        assert await db.count_shorteners() == 1

    run(scenario)


def test_admin_usage_on_bad_arguments():
    async def scenario():
        await fresh()
        ctx = make_context()
        await admin.removesite_command(make_update(user_id=OWNER), SimpleNamespace(**{**vars(ctx), "args": []}))
        assert "ADMIN COMMANDS" in ctx.bot.sent[-1].text

    run(scenario)


# ---------------------------------------------------------------------------
# 7 · Provider adapters (real HTTP layer, mocked transport)
# ---------------------------------------------------------------------------


def test_family_adapter_success_json_text_and_errors():
    async def scenario():
        await fresh()
        assert await shorten("arolinks", "arolinks.com", "k", "https://example.com") == "https://arolinks.com/abc123"

        STATE["provider"] = "text"
        assert await shorten("gplinks", "gplinks.com", "k", "https://example.com") == "https://gplinks.com/txt99"

        for behaviour, kind in (
            ("error_payload", "provider"),
            ("http500", "http"),
            ("html", "bad_response"),
            ("timeout", "timeout"),
            ("connect_error", "network"),
        ):
            STATE["provider"] = behaviour
            with pytest.raises(ShortenerError) as excinfo:
                await shorten("arolinks", "arolinks.com", "k", "https://example.com")
            assert excinfo.value.kind == kind, f"{behaviour} -> {excinfo.value.kind}"

        # An empty body is the family's way of saying "bad key in text mode".
        STATE["provider"] = "ok"
        provider = get_provider("arolinks")
        response = httpx.Response(200, text="", headers={"content-type": "text/plain"})
        with pytest.raises(ShortenerError) as excinfo:
            provider.parse_response(response)
        assert excinfo.value.kind == "empty"

    run(scenario)


def test_liteshort_adapter_auth_and_form():
    async def scenario():
        await fresh()
        STATE["provider"] = "liteshort_ok"
        link = await shorten("liteshort", "short.example.com", "admin:pass123", "https://example.com")
        assert link == "https://short.example.com/lite1"

        STATE["provider"] = "liteshort_bad"
        with pytest.raises(ShortenerError) as excinfo:
            await shorten("liteshort", "short.example.com", "admin:wrong", "https://example.com")
        assert excinfo.value.kind == "invalid_key"
        assert "Liteshort" in excinfo.value.message

    run(scenario)


def test_provider_detection_and_labels():
    async def scenario():
        await fresh()
        assert detect_provider("https://www.arolinks.com/x") == "arolinks"
        assert detect_provider("gplinks.in") == "gplinks"
        assert detect_provider("mdiskshort.in") == "mdiskshort"
        assert detect_provider("atglinks.com") == "atlinks"
        assert detect_provider("shortest.io") == "shortest"
        assert detect_provider("liteshort.example.com") is None  # manual-only
        assert normalize_domain("HTTPS://WWW.Example.com/path?q=1") == "example.com"
        assert get_provider("gplinks").label == "GPLinks"
        assert get_provider("nope") is None

    run(scenario)


# ---------------------------------------------------------------------------
# 8 · Worker client contract
# ---------------------------------------------------------------------------


def test_worker_client_contract_and_failures():
    async def scenario():
        await fresh()
        client = WorkerClient("https://worker.test", "shared-secret")
        grant = await client.grant("https://example.com/a", ["arolinks.com"])
        assert grant["grant_slug"] and grant["finish2_url"]
        protect = await client.protect("https://arolinks.com/abc", grant["grant_slug"])
        assert protect["public_url"] == "https://worker.test/Ab12Cd34"
        status = await client.status()
        assert status["return_policy"] == "nav_only"
        assert STATE["worker_headers"][0]["x-shared-secret"] == "shared-secret"

        STATE["worker"] = "down"
        with pytest.raises(WorkerError) as excinfo:
            await client.grant("https://example.com/a", [])
        assert excinfo.value.kind == "unreachable"

        broken = WorkerClient("https://worker.test", "shared-secret")
        assert broken.configured is True
        unconfigured = WorkerClient("", "")
        with pytest.raises(WorkerError) as excinfo:
            await unconfigured.grant("https://example.com", [])
        assert excinfo.value.kind == "unconfigured"

    run(scenario)


# ---------------------------------------------------------------------------
# 9 · Key handling
# ---------------------------------------------------------------------------


def test_keys_are_encrypted_masked_and_never_logged():
    async def scenario():
        await fresh()
        ctx = make_context()
        await drive_add_flow(ctx, "arolinks.com", "plaintext-key-value")
        site = (await db.list_shorteners(USER_ID))[0]

        assert site["shortener_api_key"] != "plaintext-key-value"
        assert decrypt_secret(site["shortener_api_key"]) == "plaintext-key-value"
        assert site["shortener_api_key_hint"].endswith("alue")
        assert site["our_api_key"] not in site["shortener_api_key"]

        stored_text = json.dumps({k: str(v) for k, v in site.items()})
        assert "plaintext-key-value" not in stored_text

        logs = [doc async for doc in db.col(db.CALL_LOGS).find({})]
        assert all("plaintext-key-value" not in json.dumps({k: str(v) for k, v in doc.items()}) for doc in logs)
        assert "plaintext-key-value" not in ctx.bot.all_text()

    run(scenario)


def test_corrupt_ciphertext_fails_cleanly():
    async def scenario():
        await fresh()
        site = await add_site()
        await db.col(db.SHORTENERS).update_one(
            {"our_api_key": site["our_api_key"]}, {"$set": {"shortener_api_key": "not-a-fernet-token"}}
        )
        async with await api_client() as client:
            response = await client.post(
                "/api/shorten", headers={"X-API-Key": site["our_api_key"]}, json={"url": "https://example.com/x"}
            )
        assert response.status_code == 502
        assert response.json()["code"] == "credential_error"
        assert STATE["provider_calls"] == []

    run(scenario)
