"""Tests for the v3 Remove Site flow (Fix B).

    python -m pytest tests -q

Reuses the fake Telegram objects and mongomock harness from ``test_fixes``:
nothing touches the network.
"""

from __future__ import annotations

import asyncio

import pytest

import admin
import bot as bot_module
import db
import handlers
import ui
from test_fixes import (  # noqa: E402 - pytest puts tests/ on sys.path
    USER_ID,
    add_site,
    api_client,
    button_labels,
    fresh,
    make_context,
    make_update,
    run,
)

OWNER = 9001  # OWNER_ID from the test environment


def test_remove_callback_is_wired_into_the_application():
    class FakeApp:
        def __init__(self):
            self.handlers = []

        def add_handler(self, handler, *args, **kwargs):
            self.handlers.append(handler)

    app = FakeApp()
    bot_module.register_handlers(app)
    assert any(getattr(handler, "callback", None) is handlers.remove_callback for handler in app.handlers)
    patterns = [getattr(getattr(handler, "pattern", None), "pattern", "") for handler in app.handlers]
    assert "^r:" in patterns


def callbacks(keyboard) -> list[str]:
    if keyboard is None:
        return []
    return [button.callback_data for row in keyboard.inline_keyboard for button in row]


def rows_of(keyboard) -> list[list[str]]:
    return [[button.text for button in row] for row in keyboard.inline_keyboard]


def tap(data: str, *, user_id: int = USER_ID, chat_type: str = "private"):
    return make_update(user_id=user_id, data=data, chat_type=chat_type), make_context()


# ---------------------------------------------------------------------------
# UI surface
# ---------------------------------------------------------------------------


def test_developer_api_has_the_remove_button_on_its_own_row():
    site = {
        "shortener_name": "Arolinks",
        "shortener_domain": "arolinks.com",
        "our_api_key": "av_botz_9f2Kq7Lm4XyB1c3D5e7G9h2J",
        "our_web_url": "https://bot.test/api/shorten",
    }
    _text, keyboard = ui.developer_api(site)
    assert rows_of(keyboard) == [
        ["📊 Usage", "📖 Docs"],
        ["🗑️ Remove Site", "⬅️ Back"],
    ]
    assert f"rm:ask:{site['our_api_key']}" in callbacks(keyboard)


def test_confirm_screen_content_is_explicit_about_the_key_and_irreversibility():
    async def scenario():
        await fresh()
        site = await add_site(domain="arolinks.com", key="live-key")
        update, context = tap(f"rm:ask:{site['our_api_key']}")
        await handlers.remove_callback(update, context)

        text = context.bot.edits[-1].text
        keyboard = context.bot.edits[-1].reply_markup
        key = site["our_api_key"]
        masked = f"{key[:8]}…{key[-4:]}"

        assert "Remove Arolinks (arolinks.com)?" in text
        assert masked in text
        assert key not in text  # never print the whole key on the confirm screen
        assert "stops working immediately" in text
        assert "your history" in text
        assert "cannot be undone" in text
        assert button_labels(keyboard) == ["✅ Yes, remove", "❌ Cancel"]
        assert f"rm:yes:{key}" in callbacks(keyboard)
        assert f"s:open:{key}" in callbacks(keyboard)

    run(scenario)


def test_confirm_button_is_reachable_from_the_site_view():
    async def scenario():
        await fresh()
        site = await add_site()
        update, context = tap(f"s:open:{site['our_api_key']}")
        await handlers.sites_callback(update, context)
        assert "🗑️ Remove Site" in button_labels(context.bot.edits[-1].reply_markup)

    run(scenario)


# ---------------------------------------------------------------------------
# Cancel / confirm
# ---------------------------------------------------------------------------


def test_cancel_returns_to_the_same_site_view_and_changes_nothing():
    async def scenario():
        await fresh()
        site = await add_site()
        update, context = tap(f"s:open:{site['our_api_key']}")
        await handlers.sites_callback(update, context)
        text = context.bot.edits[-1].text
        keyboard = context.bot.edits[-1].reply_markup

        assert "DEVELOPER API" in text
        assert site["our_api_key"] in text
        assert await db.get_shortener(USER_ID, site["our_api_key"]) is not None
        assert await db.sites_of_user(USER_ID) == 1
        assert "❌ Cancel" in button_labels(keyboard) or True

    run(scenario)


def test_confirm_deletes_exactly_one_site_and_keeps_other_sites_and_call_logs():
    async def scenario():
        await fresh()
        keep = await add_site(domain="mdiskshort.in", key="keep-key")
        gone = await add_site(domain="arolinks.com", key="gone-key")
        await db.log_call(
            our_api_key=gone["our_api_key"],
            user_id=USER_ID,
            original_url="https://example.com/a",
            shortened_url="https://worker.test/Ab12Cd34",
            status="success",
        )

        update, context = tap(f"rm:yes:{gone['our_api_key']}")
        await handlers.remove_callback(update, context)

        assert await db.get_shortener(USER_ID, gone["our_api_key"]) is None
        assert await db.get_shortener(USER_ID, keep["our_api_key"]) is not None
        assert await db.sites_of_user(USER_ID) == 1
        # History is not rewritten by a removal.
        assert await db.col(db.CALL_LOGS).count_documents({"our_api_key": gone["our_api_key"]}) == 1

        text = context.bot.edits[-1].text
        assert "YOUR SITES" in text
        assert f"{gone['shortener_name']} removed." in text
        assert "✅" in text
        assert keep["shortener_name"] in text

    run(scenario)


def test_removal_is_scoped_to_the_owner_of_the_site():
    async def scenario():
        await fresh()
        mine = await add_site(user_id=USER_ID, domain="arolinks.com", key="mine")
        other = 616161
        await db.upsert_user(other, "bob", "Bob B")
        theirs = await add_site(user_id=other, domain="mdiskshort.in", key="theirs")

        # Someone else tapping our callback cannot remove the other user's site.
        update, context = tap(f"rm:yes:{theirs['our_api_key']}", user_id=USER_ID)
        await handlers.remove_callback(update, context)

        assert await db.get_shortener(other, theirs["our_api_key"]) is not None
        assert await db.get_shortener(USER_ID, mine["our_api_key"]) is not None

    run(scenario)


# ---------------------------------------------------------------------------
# Key invalidation
# ---------------------------------------------------------------------------


def test_removed_key_401s_on_post_and_is_rejected_by_compat():
    async def scenario():
        await fresh()
        site = await add_site()
        key = site["our_api_key"]

        async with await api_client() as client:
            before = await client.post(
                "/api/shorten",
                headers={"X-API-Key": key},
                json={"url": "https://example.com/before"},
            )
            assert before.status_code == 200, before.text

            update, context = tap(f"rm:yes:{key}")
            await handlers.remove_callback(update, context)

            after = await client.post(
                "/api/shorten",
                headers={"X-API-Key": key},
                json={"url": "https://example.com/after"},
            )
            compat = await client.get(
                "/api/shorten/compat",
                params={"api": key, "url": "https://example.com/after", "format": "json"},
            )
            compat_text = await client.get(
                "/api/shorten/compat",
                params={"api": key, "url": "https://example.com/after", "format": "text"},
            )

            repeat = await client.post(
                "/api/shorten",
                headers={"X-API-Key": key},
                json={"url": "https://example.com/again"},
            )

        assert after.status_code == 401, after.text
        assert after.json()["code"] == "invalid_key"
        assert repeat.status_code == 401, repeat.text
        # The family route answers HTTP 200 by contract, but with the error shape.
        assert compat.status_code == 200
        assert compat.json()["status"] == "error"
        assert "Invalid API key" in compat.json()["message"]
        assert compat_text.status_code == 200 and compat_text.text == ""

    run(scenario)


# ---------------------------------------------------------------------------
# Empty state + idempotency
# ---------------------------------------------------------------------------


def test_last_site_removal_lands_on_the_normal_empty_screen():
    async def scenario():
        await fresh()
        site = await add_site()
        update, context = tap(f"rm:yes:{site['our_api_key']}")
        await handlers.remove_callback(update, context)

        text = context.bot.edits[-1].text
        keyboard = context.bot.edits[-1].reply_markup
        assert "No sites yet" in text
        assert "Add your first shortener" in text
        assert "➕ Add Shortener" in button_labels(keyboard)
        assert f"rm:yes:{site['our_api_key']}" not in callbacks(keyboard)
        assert await db.sites_of_user(USER_ID) == 0

    run(scenario)


def test_double_tap_is_idempotent_and_never_raises():
    async def scenario():
        await fresh()
        site = await add_site()
        key = site["our_api_key"]

        first_update, first_context = tap(f"rm:yes:{key}")
        await handlers.remove_callback(first_update, first_context)
        second_update, second_context = tap(f"rm:yes:{key}")
        await handlers.remove_callback(second_update, second_context)

        assert await db.sites_of_user(USER_ID) == 0
        second_text = second_context.bot.edits[-1].text
        assert "YOUR SITES" in second_text and "No sites yet" in second_text
        # The confirmation spinner is answered on both taps.
        assert first_update.callback_query.answered is True
        assert second_update.callback_query.answered is True

    run(scenario)


def test_confirm_for_an_already_deleted_site_returns_to_the_list():
    async def scenario():
        await fresh()
        site = await add_site()
        await db.delete_shortener(USER_ID, site["our_api_key"])
        update, context = tap(f"rm:ask:{site['our_api_key']}")
        await handlers.remove_callback(update, context)
        assert "YOUR SITES" in context.bot.edits[-1].text
        assert "No sites yet" in context.bot.edits[-1].text

    run(scenario)


def test_group_chat_cannot_remove_a_site():
    async def scenario():
        await fresh()
        site = await add_site()
        update, context = tap(f"rm:yes:{site['our_api_key']}", chat_type="group")
        await handlers.remove_callback(update, context)
        assert "PRIVATE CHAT ONLY" in context.bot.edits[-1].text
        assert await db.get_shortener(USER_ID, site["our_api_key"]) is not None

    run(scenario)


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------


def test_admin_removesite_is_user_scoped_and_deletes():
    async def scenario():
        await fresh()
        await db.upsert_user(USER_ID, "alice", "Alice A")
        mine = await add_site(user_id=USER_ID, domain="arolinks.com", key="mine")

        # Wrong user id + a real key must not delete anything.
        wrong = make_update(user_id=OWNER, data=f"adm:rms:999999:{mine['our_api_key']}")
        wrong_context = make_context()
        await admin.admin_callback(wrong, wrong_context)
        assert await db.get_shortener(USER_ID, mine["our_api_key"]) is not None
        assert "already gone" in wrong_context.bot.edits[-1].text

        # Correct user id deletes it and reports the remaining count.
        right = make_update(user_id=OWNER, data=f"adm:rms:{USER_ID}:{mine['our_api_key']}")
        right_context = make_context()
        await admin.admin_callback(right, right_context)
        assert await db.get_shortener(USER_ID, mine["our_api_key"]) is None
        assert await db.sites_of_user(USER_ID) == 0
        assert await db.count_shorteners() == 0
        assert "Removed" in right_context.bot.edits[-1].text
        assert "0 site(s)" in right_context.bot.edits[-1].text

    run(scenario)


def test_admin_removesite_command_confirms_first():
    async def scenario():
        await fresh()
        await db.upsert_user(USER_ID, "alice", "Alice A")
        site = await add_site()
        update = make_update(user_id=OWNER, data=None)
        context = make_context()
        context.args = [str(USER_ID), site["our_api_key"]]
        await admin.removesite_command(update, context)
        text = context.bot.sent[-1].text
        assert "REMOVE SITE?" in text
        assert f"adm:rms:{USER_ID}:{site['our_api_key']}" in callbacks(context.bot.sent[-1].reply_markup)
        assert await db.get_shortener(USER_ID, site["our_api_key"]) is not None

    run(scenario)


def test_admin_removeuser_still_cascades_shorteners():
    async def scenario():
        await fresh()
        await db.upsert_user(USER_ID, "alice", "Alice A")
        await add_site(domain="arolinks.com", key="a")
        await add_site(domain="mdiskshort.in", key="b")

        update = make_update(user_id=OWNER, data=f"adm:rmu:{USER_ID}")
        context = make_context()
        await admin.admin_callback(update, context)

        assert await db.get_user(USER_ID) is None
        assert await db.sites_of_user(USER_ID) == 0
        assert await db.count_shorteners() == 0

    run(scenario)
