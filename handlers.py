"""All user-facing bot handlers: commands, menus, the add-shortener flow, screens.

Every callback answers the query first (so the Telegram spinner stops) and every
screen is produced by :mod:`ui`, so copy and layout stay consistent.
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import db
import ui
from shortener import (
    GENERIC,
    GENERIC_LABEL,
    PROBE_SUCCESS,
    PROVIDER_ORDER,
    ShortenerError,
    detect_provider,
    label_for,
    probe,
    shorten,
)
from utils import (
    cfg,
    clamp_page,
    encrypt_secret,
    mask_secret,
    normalize_domain,
    random_test_url,
    split_pages,
)
from worker_client import WorkerClient, WorkerError

log = logging.getLogger(__name__)

ADD_DOMAIN, ADD_KEY, ADD_PROVIDER = range(3)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def chat_id_of(update: Update) -> int:
    return update.effective_chat.id


def user_of(update: Update):
    return update.effective_user


def is_private(update: Update) -> bool:
    return getattr(update.effective_chat, "type", "private") == "private"


async def reply(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, keyboard=None):
    return await context.bot.send_message(
        chat_id=chat_id_of(update),
        text=text,
        reply_markup=keyboard,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def _safe_send(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, keyboard=None):
    """Send a fresh screen; a delivery failure is logged, never raised."""
    try:
        return await reply(update, context, text, keyboard)
    except Exception:  # noqa: BLE001 - a screen must never crash a handler
        log.exception("could not deliver a screen")
        return None


def _is_not_modified(exc: Exception) -> bool:
    return "message is not modified" in str(exc).lower()


async def edit(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, keyboard=None):
    """Edit the screen in place, safely.

    * "message is not modified" (a re-tapped identical screen) is ignored.
    * Any other BadRequest — over-long text included — falls back to sending a
      fresh message with the same keyboard, so no screen ever dies silently.
    """
    query = getattr(update, "callback_query", None)
    message = getattr(query, "message", None) if query is not None else None
    if query is None or message is None:
        return await _safe_send(update, context, text, keyboard)
    try:
        return await context.bot.edit_message_text(
            chat_id=message.chat.id,
            message_id=message.message_id,
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if _is_not_modified(exc):
            log.info("edit skipped: message is not modified")
            return None
        log.warning("edit_message_text failed (%s) — sending a fresh message", exc)
        return await _safe_send(update, context, text, keyboard)
    except Exception as exc:  # noqa: BLE001 - network hiccups must not lose the screen
        log.warning("edit_message_text failed (%s) — sending a fresh message", type(exc).__name__)
        return await _safe_send(update, context, text, keyboard)


async def _ack(update: Update) -> None:
    query = getattr(update, "callback_query", None)
    if query is not None:
        try:
            await query.answer()
        except Exception:  # noqa: BLE001 - an expired query must not break the screen
            pass


async def register(update: Update) -> dict:
    user = user_of(update)
    doc, _created = await db.upsert_user(
        user.id,
        getattr(user, "username", None),
        getattr(user, "full_name", None),
    )
    return doc


def display_name(update: Update) -> str:
    user = user_of(update)
    return getattr(user, "full_name", None) or getattr(user, "username", None) or "there"


def _clear_add_state(context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in ("add_domain", "add_key", "add_provider", "add_message_id"):
        context.user_data.pop(key, None)


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------


async def dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE, returning: bool = True) -> None:
    sites = await db.list_shorteners(user_of(update).id)
    total_calls = sum(int(site.get("total_calls", 0) or 0) for site in sites)
    text, keyboard = ui.welcome(display_name(update), len(sites), total_calls, returning)
    await reply(update, context, text, keyboard)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_private(update):
        await reply(update, context, ui.need_private_chat())
        return
    _doc, created = await db.upsert_user(
        user_of(update).id,
        getattr(user_of(update), "username", None),
        getattr(user_of(update), "full_name", None),
    )
    await dashboard(update, context, returning=not created)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await reply(update, context, ui.HELP_TEXT, ui.back_only("m:home", "🏠 Home"))


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _clear_add_state(context)
    if context.user_data.get("add_state"):
        context.user_data.pop("add_state", None)
    text, keyboard = ui.cancelled()
    await reply(update, context, text, keyboard)


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _ack(update)
    data = update.callback_query.data
    user_id = user_of(update).id

    if not is_private(update):
        await edit(update, context, ui.need_private_chat())
        return

    if data == "m:home":
        sites = await db.list_shorteners(user_id)
        total_calls = sum(int(site.get("total_calls", 0) or 0) for site in sites)
        text, keyboard = ui.welcome(display_name(update), len(sites), total_calls, True)
        await edit(update, context, text, keyboard)
        return

    if data == "m:sites":
        sites = await db.list_shorteners(user_id)
        text, keyboard = ui.sites_list(sites)
        await edit(update, context, text, keyboard)
        return

    if data == "m:stats":
        await show_statistics(update, context, int(context.user_data.get("stat_index", 0)))
        return

    if data == "m:history":
        await show_history(update, context, 1)
        return

    if data == "m:logs":
        await show_logs(update, context, 1)
        return

    if data == "m:security":
        await show_security(update, context)
        return

    if data == "m:settings":
        prefs = await db.get_user_settings(user_id)
        text, keyboard = ui.settings_screen(prefs)
        await edit(update, context, text, keyboard)
        return

    await edit(update, context, *ui.unknown_command())


async def show_statistics(update: Update, context: ContextTypes.DEFAULT_TYPE, index: int) -> None:
    user_id = user_of(update).id
    sites = await db.list_shorteners(user_id)
    if sites:
        index = max(0, min(index, len(sites) - 1))
        context.user_data["stat_index"] = index
    last_ts = await db.user_last_activity(user_id)
    text, keyboard = ui.statistics(sites, index, last_ts)
    await edit(update, context, text, keyboard)


async def statistics_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _ack(update)
    data = update.callback_query.data
    try:
        index = int(data.split(":")[-1])
    except (ValueError, IndexError):
        index = 0
    await show_statistics(update, context, index)


async def show_history(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int) -> None:
    user_id = user_of(update).id
    sites = await db.list_shorteners(user_id)
    names = {site.get("our_api_key"): site.get("shortener_name") for site in sites}

    total = await db.col("call_logs").count_documents({"user_id": user_id, "status": "success"})
    pages = split_pages(total, ui.PAGE_SIZE)
    page = clamp_page(page, pages)
    items, _total = await db.success_logs(user_id, page, ui.PAGE_SIZE)
    for item in items:
        item["shortener_name"] = names.get(item.get("our_api_key"), "")
    text, keyboard = ui.history_page(items, page, pages, total)
    await edit(update, context, text, keyboard)


async def history_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _ack(update)
    try:
        page = int(update.callback_query.data.split(":")[-1])
    except (ValueError, IndexError):
        page = 1
    await show_history(update, context, page)


async def show_logs(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int) -> None:
    user_id = user_of(update).id
    sites = await db.list_shorteners(user_id)
    names = {site.get("our_api_key"): site.get("shortener_name") for site in sites}
    total = await db.col("call_logs").count_documents({"user_id": user_id})
    pages = split_pages(total, ui.PAGE_SIZE)
    page = clamp_page(page, pages)
    items, _total = await db.list_logs(user_id, page, ui.PAGE_SIZE)
    text, keyboard = ui.logs_page(items, page, pages, total, names)
    await edit(update, context, text, keyboard)


async def logs_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _ack(update)
    try:
        page = int(update.callback_query.data.split(":")[-1])
    except (ValueError, IndexError):
        page = 1
    await show_logs(update, context, page)


async def show_security(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    status = None
    try:
        status = await WorkerClient().status()
    except WorkerError as exc:
        log.warning("worker status unavailable: %s", exc.message)
    text, keyboard = ui.security(status)
    await edit(update, context, text, keyboard)


async def sites_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _ack(update)
    data = update.callback_query.data
    user_id = user_of(update).id
    key = data.split(":", 2)[-1]

    site = await db.get_shortener(user_id, key)
    if site is None:
        text, keyboard = ui.sites_list(await db.list_shorteners(user_id))
        await edit(update, context, text, keyboard)
        return

    if data.startswith("s:open:"):
        text, keyboard = ui.developer_api(site)
    elif data.startswith("s:usage:"):
        sites = await db.list_shorteners(user_id)
        index = next((i for i, item in enumerate(sites) if item.get("our_api_key") == key), 0)
        await show_statistics(update, context, index)
        return
    elif data.startswith("s:docs:"):
        text, keyboard = ui.docs(site)
    else:
        text, keyboard = ui.developer_api(site)
    await edit(update, context, text, keyboard)


async def remove_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove-Site flow: ``rm:ask:<key>`` -> confirm, ``rm:yes:<key>`` -> delete.

    Deletion is scoped to (user_id, our_api_key) so one user can never remove
    another user's site, and it is idempotent: confirming an already-removed key
    just returns to the list instead of failing.
    """
    await _ack(update)
    data = update.callback_query.data or ""
    user_id = user_of(update).id

    if not is_private(update):
        await edit(update, context, ui.need_private_chat())
        return

    parts = data.split(":", 2)
    if len(parts) != 3 or parts[0] != "rm" or parts[1] not in ("ask", "yes") or not parts[2]:
        await edit(update, context, *ui.error_screen("bad remove callback"))
        return

    action, key = parts[1], parts[2]
    try:
        site = await db.get_shortener(user_id, key)

        if action == "ask":
            if site is None:
                text, keyboard = ui.sites_list(
                    await db.list_shorteners(user_id), "That site was already gone."
                )
            else:
                text, keyboard = ui.remove_site_confirm(site)
            await edit(update, context, text, keyboard)
            return

        # action == "yes" — a double-tap lands here after the first delete.
        if site is None:
            text, keyboard = ui.sites_list(
                await db.list_shorteners(user_id), "That site was already gone."
            )
            await edit(update, context, text, keyboard)
            return

        label = site.get("shortener_name") or site.get("shortener_domain") or "Site"
        site_id = site.get("_id")
        if site_id is not None:
            deleted = await db.delete_shortener_by_id(user_id, site_id)
        else:  # defensive: a row without _id still only ever matches this user
            deleted = await db.delete_shortener(user_id, key)
        log.info("removed site %s for user %s (deleted=%s)", key[:8], user_id, deleted)
        text, keyboard = ui.sites_list(await db.list_shorteners(user_id), f"✅ {label} removed.")
        await edit(update, context, text, keyboard)
    except Exception:  # noqa: BLE001 - the callback must always answer visibly
        log.exception("remove-site callback failed for user %s", user_id)
        try:
            await edit(update, context, *ui.error_screen("remove site"))
        except Exception:  # noqa: BLE001
            log.warning("could not deliver the remove-site error screen")


async def settings_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _ack(update)
    user_id = user_of(update).id
    data = update.callback_query.data

    if data == "set:notifications":
        prefs = await db.get_user_settings(user_id)
        await db.set_user_setting(user_id, "notifications", not bool(prefs.get("notifications", True)))
    elif data == "set:provider":
        prefs = await db.get_user_settings(user_id)
        await db.set_user_setting(user_id, "default_provider", ui.next_provider(prefs.get("default_provider", "auto")))
    elif data == "set:reset":
        for name, value in db.DEFAULT_USER_SETTINGS.items():
            await db.set_user_setting(user_id, name, value)

    prefs = await db.get_user_settings(user_id)
    text, keyboard = ui.settings_screen(prefs)
    await edit(update, context, text, keyboard)


# ---------------------------------------------------------------------------
# Add-shortener conversation
# ---------------------------------------------------------------------------


async def add_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack(update)
    _clear_add_state(context)
    context.user_data["add_state"] = "domain"
    text, keyboard = ui.add_domain_prompt()
    await edit(update, context, text, keyboard)
    return ADD_DOMAIN


async def add_domain(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    raw = (update.message.text or "").strip()
    domain = normalize_domain(raw)
    if not domain:
        await reply(
            update,
            context,
            "❌ <b>That is not a domain</b>\n"
            f"{ui.SEP}\n\n"
            f"<code>{ui.esc(raw)[:80]}</code> does not look like a shortener address.\n\n"
            "Send just the domain — for example <code>arolinks.com</code> — or /cancel.",
        )
        return ADD_DOMAIN

    user_id = user_of(update).id
    existing = await db.get_shortener_by_domain(user_id, domain)
    if existing:
        _clear_add_state(context)
        text, keyboard = ui.add_duplicate(domain)
        await reply(update, context, text, keyboard)
        return ConversationHandler.END

    context.user_data["add_state"] = "key"
    context.user_data["add_domain"] = domain

    provider = detect_provider(domain)
    if provider is None:
        prefs = await db.get_user_settings(user_id)
        chosen = prefs.get("default_provider", "auto")
        if chosen != "auto" and chosen in PROVIDER_ORDER:
            provider = chosen

    if provider is None:
        # Unknown domain: take the key, then run the universal family probe.
        # No provider menu here — that is the deliberate override later.
        context.user_data["add_provider"] = GENERIC
        context.user_data["add_state"] = "key"
        text, keyboard = ui.add_key_prompt(domain, GENERIC_LABEL, generic=True)
        await reply(update, context, text, keyboard)
        return ADD_KEY

    context.user_data["add_provider"] = provider
    text, keyboard = ui.add_key_prompt(domain, label_for(provider))
    await reply(update, context, text, keyboard)
    return ADD_KEY


async def add_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    key = (update.message.text or "").strip()
    if not key or len(key) > 200 or any(ch.isspace() for ch in key):
        await reply(
            update,
            context,
            "❌ <b>That does not look like a key</b>\n"
            f"{ui.SEP}\n\n"
            "Send the key exactly as your shortener shows it — one line, no spaces.",
        )
        return ADD_KEY

    context.user_data["add_key"] = key
    provider = context.user_data.get("add_provider")
    if not provider:
        context.user_data["add_state"] = "provider"
        text, keyboard = ui.add_provider_prompt(context.user_data.get("add_domain", ""))
        await reply(update, context, text, keyboard)
        return ADD_PROVIDER
    return await validate_and_save(update, context, provider)


async def add_provider(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack(update)
    provider = update.callback_query.data.split(":", 2)[-1]
    if provider not in PROVIDER_ORDER:
        text, keyboard = ui.add_provider_prompt(context.user_data.get("add_domain", ""))
        await edit(update, context, text, keyboard)
        return ADD_PROVIDER
    context.user_data["add_provider"] = provider
    if not context.user_data.get("add_key"):
        context.user_data["add_state"] = "key"
        text, keyboard = ui.add_key_prompt(context.user_data.get("add_domain", ""), label_for(provider))
        await edit(update, context, text, keyboard)
        return ADD_KEY
    return await validate_and_save(update, context, provider)


async def add_retry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack(update)
    domain = context.user_data.get("add_domain", "")
    context.user_data.pop("add_key", None)
    context.user_data["add_state"] = "key"
    provider = context.user_data.get("add_provider")
    text, keyboard = ui.add_key_prompt(domain, label_for(provider) if provider else "your provider")
    await edit(update, context, text, keyboard)
    return ADD_KEY


async def add_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await _ack(update)
    _clear_add_state(context)
    text, keyboard = ui.cancelled()
    await edit(update, context, text, keyboard)
    return ConversationHandler.END


async def validate_and_save(update: Update, context: ContextTypes.DEFAULT_TYPE, provider: str) -> int:
    user_id = user_of(update).id
    domain = context.user_data.get("add_domain", "")
    api_key = context.user_data.get("add_key", "")
    provider_label = label_for(provider)

    if provider == GENERIC:
        return await validate_generic_and_save(update, context, domain, api_key)

    await edit(update, context, ui.validating(domain, provider_label))

    test_url = random_test_url()
    try:
        await shorten(provider, domain, api_key, test_url)
    except ShortenerError as exc:
        log.info("validation failed for %s: %s", domain, exc.kind)
        text, keyboard = ui.add_failure(domain, provider_label, exc.message)
        await edit(update, context, text, keyboard)
        return ADD_KEY
    except Exception as exc:  # noqa: BLE001 - never leave the user on a spinner
        log.exception("unexpected validation error: %s", exc)
        text, keyboard = ui.add_failure(
            domain, provider_label, "Unexpected error while testing this site. Try again in a moment."
        )
        await edit(update, context, text, keyboard)
        return ADD_KEY

    try:
        site = await db.add_shortener(
            user_id=user_id,
            shortener_name=provider_label,
            shortener_domain=domain,
            provider_id=provider,
            shortener_api_key_enc=encrypt_secret(api_key),
            shortener_api_key_hint=mask_secret(api_key),
            our_web_url=_web_url(),
        )
    except db.AlreadyExists:
        _clear_add_state(context)
        text, keyboard = ui.add_duplicate(domain)
        await edit(update, context, text, keyboard)
        return ConversationHandler.END

    _clear_add_state(context)
    text, keyboard = ui.add_success(site)
    await edit(update, context, text, keyboard)
    return ConversationHandler.END


async def validate_generic_and_save(
    update: Update, context: ContextTypes.DEFAULT_TYPE, domain: str, api_key: str
) -> int:
    """Verify an unknown domain through the universal family probe, then save it."""
    user_id = user_of(update).id
    await edit(update, context, ui.validating(domain, GENERIC_LABEL))

    try:
        outcome = await probe(domain, api_key, random_test_url())
    except Exception as exc:  # noqa: BLE001 - probe already classifies everything
        log.exception("generic probe raised: %s", type(exc).__name__)
        text, keyboard = ui.add_verify_failure(domain, None)
        await edit(update, context, text, keyboard)
        return ADD_KEY

    if outcome.status != PROBE_SUCCESS:
        log.info("generic probe rejected %s: %s", domain, outcome.status)
        # FAMILY_ERROR -> the provider's own sentence; anything else -> generic hint.
        text, keyboard = ui.add_verify_failure(domain, outcome.message)
        await edit(update, context, text, keyboard)
        return ADD_KEY

    try:
        site = await db.add_shortener(
            user_id=user_id,
            shortener_name=GENERIC_LABEL,
            shortener_domain=domain,
            provider_id=GENERIC,
            shortener_api_key_enc=encrypt_secret(api_key),
            shortener_api_key_hint=mask_secret(api_key),
            our_web_url=_web_url(),
        )
    except db.AlreadyExists:
        _clear_add_state(context)
        text, keyboard = ui.add_duplicate(domain)
        await edit(update, context, text, keyboard)
        return ConversationHandler.END

    _clear_add_state(context)
    text, keyboard = ui.add_success(site)
    await edit(update, context, text, keyboard)
    return ConversationHandler.END


async def add_choose_provider(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Deliberate override: show the named-provider picker instead of the probe."""
    await _ack(update)
    domain = context.user_data.get("add_domain", "")
    context.user_data.pop("add_provider", None)
    context.user_data["add_state"] = "provider"
    text, keyboard = ui.add_provider_prompt(domain)
    await edit(update, context, text, keyboard)
    return ADD_PROVIDER


def _web_url() -> str:
    base = cfg("OUR_WEB_URL", "").rstrip("/")
    if not base:
        return "https://your-service.onrender.com/api/shorten"
    return f"{base}/api/shorten"


def build_conversation() -> ConversationHandler:
    """The add-shortener flow, wired exactly as the bot registers it."""
    cancel = [CommandHandler("cancel", add_cancel)]
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(add_start, pattern=r"^add:new$")],
        states={
            ADD_DOMAIN: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, add_domain),
                CallbackQueryHandler(add_start, pattern=r"^add:new$"),
                CallbackQueryHandler(add_cancel, pattern=r"^add:cancel$"),
            ],
            ADD_KEY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, add_key),
                CallbackQueryHandler(add_retry, pattern=r"^add:retry$"),
                CallbackQueryHandler(add_choose_provider, pattern=r"^add:providers$"),
                CallbackQueryHandler(add_cancel, pattern=r"^add:cancel$"),
                CallbackQueryHandler(add_start, pattern=r"^add:new$"),
            ],
            ADD_PROVIDER: [
                CallbackQueryHandler(add_provider, pattern=r"^add:provider:"),
                CallbackQueryHandler(add_choose_provider, pattern=r"^add:providers$"),
                CallbackQueryHandler(add_cancel, pattern=r"^add:cancel$"),
                CallbackQueryHandler(add_start, pattern=r"^add:new$"),
            ],
        },
        fallbacks=cancel,
        allow_reentry=True,
        per_chat=True,
        per_user=True,
        per_message=False,
    )


# ---------------------------------------------------------------------------
# Fallbacks
# ---------------------------------------------------------------------------


async def unknown_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_private(update):
        return
    text, keyboard = ui.unknown_command()
    await reply(update, context, text, keyboard)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("handler error", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat is not None:
        text, keyboard = ui.error_screen()
        try:
            await reply(update, context, text, keyboard)
        except Exception:  # noqa: BLE001 - the error path must not raise
            log.warning("could not deliver the error screen")
