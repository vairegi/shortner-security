"""PTB application setup: webhook mode, handler wiring, webhook registration."""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

import admin
import handlers
from utils import cfg

log = logging.getLogger(__name__)


def build_application() -> Application:
    """Build the PTB application (no polling — the webhook delivers updates)."""
    token = cfg("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN is not set")
    application = (
        Application.builder()
        .token(token)
        .updater(None)  # webhook mode only
        .build()
    )
    register_handlers(application)
    application.add_error_handler(handlers.error_handler)
    return application


def register_handlers(application: Application) -> None:
    application.add_handler(CommandHandler("start", handlers.start))
    application.add_handler(CommandHandler("help", handlers.help_command))
    application.add_handler(CommandHandler("cancel", handlers.cancel_command))

    # The conversation goes first so its text/callback steps win over the
    # generic menu handlers while a flow is active.
    application.add_handler(handlers.build_conversation())

    application.add_handler(CallbackQueryHandler(handlers.menu_callback, pattern=r"^m:"))
    application.add_handler(CallbackQueryHandler(handlers.sites_callback, pattern=r"^s:"))
    application.add_handler(CallbackQueryHandler(handlers.statistics_callback, pattern=r"^stat:"))
    application.add_handler(CallbackQueryHandler(handlers.history_callback, pattern=r"^h:"))
    application.add_handler(CallbackQueryHandler(handlers.logs_callback, pattern=r"^l:"))
    application.add_handler(CallbackQueryHandler(handlers.settings_callback, pattern=r"^set:"))

    admin.register(application)

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.unknown_text))


async def set_webhook(application: Application) -> bool:
    """Register the Render URL with Telegram. Returns True when it was set."""
    base = cfg("OUR_WEB_URL").rstrip("/")
    secret = cfg("WEBHOOK_SECRET")
    if not base or not secret:
        log.warning("OUR_WEB_URL/WEBHOOK_SECRET missing — webhook not registered")
        return False
    url = f"{base}/webhook"
    await application.bot.set_webhook(
        url=url,
        secret_token=secret,
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )
    log.info("webhook registered: %s", url)
    return True
