"""Owner-only admin commands.

Every command and every callback re-checks two things: it is a private chat and the
sender is ``OWNER_ID``. An unauthorised caller gets a clean refusal with no data.
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

import db
import ui
from handlers import edit, is_private, reply
from utils import clamp_page, owner_id, split_pages

log = logging.getLogger(__name__)

USERS_PER_PAGE = 10


def is_owner(update: Update) -> bool:
    user = getattr(update, "effective_user", None)
    if user is None:
        return False
    return int(getattr(user, "id", 0)) == owner_id() and owner_id() != 0


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Return True when this update may run admin work; otherwise refuse."""
    if is_owner(update) and is_private(update):
        return True
    text, keyboard = ui.admin_denied()
    try:
        await reply(update, context, text, keyboard)
    except Exception:  # noqa: BLE001 - refusal must never raise
        log.warning("could not deliver admin refusal")
    return False


def _args(context: ContextTypes.DEFAULT_TYPE) -> list[str]:
    return list(getattr(context, "args", None) or [])


async def _dashboard_text() -> tuple[str, object]:
    users = await db.count_users()
    sites = await db.count_shorteners()
    calls = await db.calls_total()
    ok = await db.calls_success_total()
    return ui.admin_dashboard(users, sites, calls, ok)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    if not is_private(update):
        return
    text, keyboard = await _dashboard_text()
    await reply(update, context, text, keyboard)


async def show_users(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int) -> None:
    users, total = await db.list_users(max(1, page), USERS_PER_PAGE)
    pages = split_pages(total, USERS_PER_PAGE)
    page = clamp_page(page, pages)
    if page != max(1, page):
        users, total = await db.list_users(page, USERS_PER_PAGE)
    counts: dict[int, int] = {}
    for user in users:
        counts[int(user.get("user_id", 0))] = await db.sites_of_user(int(user.get("user_id", 0)))
    text, keyboard = ui.admin_users(users, page, pages, total, counts)
    await edit(update, context, text, keyboard)


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    await show_users(update, context, 1)


async def usersites_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    args = _args(context)
    if not args or not args[0].lstrip("-").isdigit():
        await reply(update, context, ui.admin_usage())
        return
    user_id = int(args[0])
    user = await db.get_user(user_id)
    if user is None:
        await reply(
            update,
            context,
            f"❌ <b>NO SUCH USER</b>\n{ui.SEP}\n\nNo user with ID <code>{user_id}</code>.",
        )
        return
    sites = await db.list_shorteners(user_id)
    text, keyboard = ui.admin_user_sites(user, sites)
    await reply(update, context, text, keyboard)


async def removesite_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    args = _args(context)
    if len(args) != 2 or not args[0].lstrip("-").isdigit():
        await reply(update, context, ui.admin_usage())
        return
    user_id = int(args[0])
    key = args[1]
    user = await db.get_user(user_id)
    site = await db.get_shortener(user_id, key)
    if user is None or site is None:
        await reply(
            update,
            context,
            "❌ <b>SITE NOT FOUND</b>\n"
            f"{ui.SEP}\n\n"
            f"No site <code>{ui.esc(key)}</code> under user <code>{user_id}</code>.\n"
            f"<i>Check the key with /usersites {user_id}.</i>",
        )
        return
    text, keyboard = ui.admin_confirm_removesite(user, site)
    await reply(update, context, text, keyboard)


async def removeuser_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    args = _args(context)
    if not args or not args[0].lstrip("-").isdigit():
        await reply(update, context, ui.admin_usage())
        return
    user_id = int(args[0])
    user = await db.get_user(user_id)
    if user is None:
        await reply(
            update,
            context,
            f"❌ <b>NO SUCH USER</b>\n{ui.SEP}\n\nNo user with ID <code>{user_id}</code>.",
        )
        return
    sites = await db.sites_of_user(user_id)
    total, _ok = await db.calls_of_user(user_id)
    text, keyboard = ui.admin_confirm_removeuser(user, sites, total)
    await reply(update, context, text, keyboard)


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await guard(update, context):
        return
    users = await db.count_users()
    sites = await db.count_shorteners()
    today = await db.calls_today()
    all_time = await db.calls_total()
    ok = await db.calls_success_total()
    text, keyboard = ui.admin_stats(users, sites, today, all_time, ok)
    await reply(update, context, text, keyboard)


# ---------------------------------------------------------------------------
# Callbacks (buttons on the admin screens)
# ---------------------------------------------------------------------------


async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from handlers import _ack  # local import avoids a cycle at module load

    await _ack(update)
    if not await guard(update, context):
        return
    data = update.callback_query.data

    if data == "adm:home":
        text, keyboard = await _dashboard_text()
        await edit(update, context, text, keyboard)
        return

    if data.startswith("adm:users:"):
        try:
            page = int(data.split(":")[-1])
        except (ValueError, IndexError):
            page = 1
        await show_users(update, context, page)
        return

    if data == "adm:stats":
        users = await db.count_users()
        sites = await db.count_shorteners()
        today = await db.calls_today()
        all_time = await db.calls_total()
        ok = await db.calls_success_total()
        text, keyboard = ui.admin_stats(users, sites, today, all_time, ok)
        await edit(update, context, text, keyboard)
        return

    if data.startswith("adm:rms:"):
        parts = data.split(":")
        if len(parts) != 4 or not parts[2].lstrip("-").isdigit():
            await edit(update, context, *ui.error_screen("bad admin callback"))
            return
        user_id, key = int(parts[2]), parts[3]
        site = await db.get_shortener(user_id, key)
        if site is None:
            await edit(update, context, *ui.admin_done("That site was already gone."))
            return
        deleted = await db.delete_shortener(user_id, key)
        remaining = await db.sites_of_user(user_id)
        log.info("admin removed site %s for user %s (deleted=%s)", key[:8], user_id, deleted)
        text, keyboard = ui.admin_done(
            f"Removed {site.get('shortener_name')} ({site.get('shortener_domain')}) "
            f"from user {user_id}. They now have {remaining} site(s)."
        )
        await edit(update, context, text, keyboard)
        return

    if data.startswith("adm:rmu:"):
        try:
            user_id = int(data.split(":")[-1])
        except (ValueError, IndexError):
            await edit(update, context, *ui.error_screen("bad admin callback"))
            return
        user = await db.get_user(user_id)
        if user is None:
            await edit(update, context, *ui.admin_done("That user was already gone."))
            return
        sites = await db.sites_of_user(user_id)
        await db.delete_user(user_id)
        log.info("admin deleted user %s with %s sites", user_id, sites)
        text, keyboard = ui.admin_done(f"Deleted user {user_id} and {sites} site(s).")
        await edit(update, context, text, keyboard)
        return

    await edit(update, context, *ui.unknown_command())


COMMANDS = {
    "admin": admin_command,
    "users": users_command,
    "usersites": usersites_command,
    "removesite": removesite_command,
    "removeuser": removeuser_command,
    "stats": stats_command,
}


def register(application) -> None:
    from telegram.ext import CallbackQueryHandler, CommandHandler

    for name, handler in COMMANDS.items():
        application.add_handler(CommandHandler(name, handler))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^adm:"))
