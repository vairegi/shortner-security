"""Every screen the bot can show.

Keeping all copy in one module is what makes the interface consistent: the same
separator, the same box glyphs, the same emoji vocabulary, the same empty-state
voice. Handlers only pass data in and get ``(text, keyboard)`` back.

All user-controlled values go through :func:`utils.esc` — the bot sends
``parse_mode=HTML`` and a domain, username or error string must never be able to
break the layout or inject markup.
"""

from __future__ import annotations

from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from shortener import PROVIDER_ORDER, PROVIDERS, label_for
from utils import clip, esc, fmt_dt, human_int, percent

SEP = "───────────────"
PAGE_SIZE = 8

# The exact main-menu buttons from the spec, two per row.
MENU_LAYOUT = [
    [("🌐 Sites", "m:sites"), ("📊 Statistics", "m:stats")],
    [("🛡️ Security", "m:security"), ("🕐 History", "m:history")],
    [("📋 Logs", "m:logs"), ("⚙️ Settings", "m:settings")],
    [("🏠 Home", "m:home")],
]


def kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    """Build an inline keyboard from ``[[(label, callback_data), ...], ...]``."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=data) for label, data in row] for row in rows if row]
    )


def back_only(data: str = "m:home", label: str = "🏠 Back to Dashboard") -> InlineKeyboardMarkup:
    return kb([[ (label, data) ]])


def main_menu() -> InlineKeyboardMarkup:
    return kb(MENU_LAYOUT)


# ---------------------------------------------------------------------------
# Welcome / dashboard
# ---------------------------------------------------------------------------


def welcome(name: str, sites: int, calls: int, returning: bool) -> tuple[str, InlineKeyboardMarkup]:
    if returning:
        headline = f"👋 Welcome back, <b>{esc(name)}</b>"
    else:
        headline = f"👋 Welcome aboard, <b>{esc(name)}</b>"

    if sites:
        status = (
            f"┌─ ✅ <b>{sites}</b> shortener{'s' if sites != 1 else ''} connected\n"
            f"└─ 📈 <b>{human_int(calls)}</b> protected link{'s' if calls != 1 else ''} created"
        )
    else:
        status = (
            "┌─ 🌐 <b>No sites yet</b>\n"
            "└─ Add your first shortener to get an API key"
        )

    text = (
        "🛡 <b>AV BYPASS</b>\n"
        "<i>Link protection for your shortener</i>\n"
        f"{SEP}\n\n"
        f"{headline}\n\n"
        f"{status}\n\n"
        f"{SEP}\n"
        "┌─ ⚡ <b>HOW IT WORKS</b>\n"
        "│  1. Add your shortener + API key\n"
        "│  2. We verify it with a live test link\n"
        "│  3. You get a web URL and a private API key\n"
        f"└─ 4. Every link you create comes back protected\n\n"
        f"{SEP}\n"
        "<i>Pick a section below 👇</i>"
    )
    return text, main_menu()


HELP_TEXT = (
    "🛡 <b>AV BYPASS — HELP</b>\n"
    f"{SEP}\n\n"
    "<b>Getting started</b>\n"
    "1. Tap <b>🌐 Sites</b> → <b>➕ Add Shortener</b>\n"
    "2. Send your shortener domain, then its API key\n"
    "3. We create a real test link — if it works, the site is saved\n\n"
    "<b>Creating protected links</b>\n"
    "Send a POST to your site's web URL with the key in <code>X-API-Key</code>:\n"
    "<code>{\"url\": \"https://example.com/page\"}</code>\n\n"
    "<b>Commands</b>\n"
    "/start — dashboard\n"
    "/help — this message\n"
    "/cancel — stop the current step\n\n"
    f"{SEP}\n"
    "<i>Free for everyone. No plans, no limits.</i>"
)


# ---------------------------------------------------------------------------
# Sites
# ---------------------------------------------------------------------------


def sites_list(sites: list[dict], notice: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Sites screen. ``notice`` is the one-line result of the last action."""
    if not sites:
        text = (
            "🌐 <b>YOUR SITES</b>\n"
            f"{SEP}\n\n"
            "┌─ 📭 <b>No sites yet</b>\n"
            "└─ Add your first shortener to get an API key\n\n"
            "<i>A site is your shortener domain plus its API key. "
            "We test it before saving, so nothing broken ever lands here.</i>"
        )
        return text, kb([[("➕ Add Shortener", "add:new")], [("🏠 Back to Dashboard", "m:home")]])

    headline = f"<i>{len(sites)} shortener{'s' if len(sites) != 1 else ''} connected</i>"
    lines = [
        "🌐 <b>YOUR SITES</b>\n",
        SEP,
        (f"\n{esc(notice)}\n" if notice else ""),
        f"\n{headline}\n",
    ]
    for index, site in enumerate(sites, start=1):
        total = int(site.get("total_calls", 0) or 0)
        good = int(site.get("successful_calls", 0) or 0)
        lines.append(
            f"\n┌─ <b>{index}. {esc(site.get('shortener_name'))}</b>\n"
            f"│  🌍 <code>{esc(site.get('shortener_domain'))}</code>\n"
            f"│  📈 {human_int(total)} calls · {percent(good, total)} ok\n"
            f"└─ 🕐 added {fmt_dt(site.get('added_at'))}"
        )
    lines.append(f"\n{SEP}\n<i>Tap a site to open its API credentials.</i>")

    rows: list[list[tuple[str, str]]] = []
    for index, site in enumerate(sites, start=1):
        rows.append([(f"{index}. {site.get('shortener_name')}", f"s:open:{site.get('our_api_key')}")])
    rows.append([("➕ Add Shortener", "add:new")])
    rows.append([("🏠 Back to Dashboard", "m:home")])
    return "\n".join(lines), kb(rows)


def compat_web_url(site: dict) -> str:
    """The GET (family) URL for a site: the stored POST URL plus ``/compat``."""
    base = str(site.get("our_web_url") or "").rstrip("/")
    if base.endswith("/api/shorten"):
        return base + "/compat"
    return base


def developer_api(site: dict) -> tuple[str, InlineKeyboardMarkup]:
    key = site.get("our_api_key", "")
    get_url = compat_web_url(site)
    post_url = site.get("our_web_url", "")
    text = (
        "🧑‍💻 <b>DEVELOPER API</b>\n"
        "🔗 <i>Integrate this site with your system</i>\n"
        f"{SEP}\n\n"
        "┌─ 🌐 <b>SITE NAME</b>\n"
        f"│  {esc(site.get('shortener_name'))} · <code>{esc(site.get('shortener_domain'))}</code>\n"
        "├─ 🔗 <b>WEB URL</b> · GET (family)\n"
        f"│  <code>{esc(get_url)}</code>\n"
        "└─ 🔑 <b>API KEY</b>\n"
        f"   <code>{esc(key)}</code>\n\n"
        f"{SEP}\n"
        "🔄 <b>METHOD:</b> GET — works with shortener-script clients\n"
        "📥 <b>QUERY:</b> <code>api</code> · <code>url</code> · "
        "<code>format=json|text</code>\n"
        "📤 <b>SUCCESS:</b> <code>{\"status\":\"success\",\"shortenedUrl\":\"…\"}</code>\n\n"
        f"{SEP}\n"
        "🅿️ <b>POST ALTERNATIVE</b> (native JSON API)\n"
        f"│  <code>{esc(post_url)}</code>\n"
        "│  <b>HEADERS:</b> <code>X-API-Key</code> · <code>Content-Type: application/json</code>\n"
        "│  <b>BODY:</b> <code>{\"url\": \"https://example.com\"}</code>\n\n"
        f"{SEP}\n"
        "✅ Send requests to this URL to create protected links.\n"
        "<i>Keep the key private — anyone with it can create links on your account.</i>"
    )
    keyboard = kb(
        [
            [("📊 Usage", f"s:usage:{key}"), ("📖 Docs", f"s:docs:{key}")],
            [("🗑️ Remove Site", f"rm:ask:{key}"), ("⬅️ Back", "m:sites")],
        ]
    )
    return text, keyboard


def remove_site_confirm(site: dict) -> tuple[str, InlineKeyboardMarkup]:
    """Confirmation screen for removing one site (the key dies on confirm)."""
    key = str(site.get("our_api_key", ""))
    # The key that dies is OUR key (av_botz_…), so that is the one we mask.
    hint = f"{key[:8]}…{key[-4:]}" if len(key) > 12 else "•" * 8
    label = esc(site.get("shortener_name"))
    domain = esc(site.get("shortener_domain"))
    text = (
        f"⚠️ <b>Remove {label} ({domain})?</b>\n"
        f"{SEP}\n\n"
        f"🔑 <code>{esc(hint)}</code>\n\n"
        "Its API key stops working immediately, and calls already logged stay in\n"
        "your history.\n"
        "<b>This cannot be undone.</b>"
    )
    return text, kb(
        [
            [("✅ Yes, remove", f"rm:yes:{key}")],
            [("❌ Cancel", f"s:open:{key}")],
        ]
    )


def docs(site: dict) -> tuple[str, InlineKeyboardMarkup]:
    web_url = esc(site.get("our_web_url"))
    key = esc(site.get("our_api_key"))
    text = (
        "📖 <b>API DOCS</b>\n"
        f"{SEP}\n\n"
        "<b>1 · Request a protected link (GET, family)</b>\n"
        "<pre>curl '" + esc(compat_web_url(site)) + "?api=" + key
        + "&url=https%3A%2F%2Fexample.com%2Fpage&format=json'</pre>\n"
        "<b>2 · Same call with POST (native)</b>\n"
        "<pre>curl -X POST '" + web_url + "' \\\n"
        "  -H 'X-API-Key: " + key + "' \\\n"
        "  -H 'Content-Type: application/json' \\\n"
        "  -d '{\"url\":\"https://example.com/page\"}'</pre>\n"
        "<b>3 · Success response</b>\n"
        "<pre>{\"shortened_url\":\"https://protect.example/Ab12Cd34\",\n"
        " \"status\":\"success\"}</pre>\n"
        "<b>4 · Errors</b>\n"
        "• <code>401</code> — missing or unknown API key\n"
        "• <code>400</code> — the url is not a valid http(s) link\n"
        "• <code>502</code> — protection layer or shortener is down\n\n"
        f"{SEP}\n"
        "<i>If the protection layer cannot be reached we never return an "
        "unprotected link — the call fails instead.</i>"
    )
    return text, kb([[("⬅️ Back", f"s:open:{site.get('our_api_key')}")]])


# ---------------------------------------------------------------------------
# Statistics / History / Logs
# ---------------------------------------------------------------------------


def statistics(sites: list[dict], active_index: int, last_activity: datetime | None) -> tuple[str, InlineKeyboardMarkup]:
    if not sites:
        text = (
            "📊 <b>STATISTICS</b>\n"
            f"{SEP}\n\n"
            "┌─ 📭 <b>Nothing to measure yet</b>\n"
            "└─ Add a shortener and your first request will show up here"
        )
        return text, kb([[("➕ Add Shortener", "add:new")], [("🏠 Back to Dashboard", "m:home")]])

    active_index = max(0, min(active_index, len(sites) - 1))
    site = sites[active_index]
    total = int(site.get("total_calls", 0) or 0)
    good = int(site.get("successful_calls", 0) or 0)
    failed = max(0, total - good)

    text = (
        "📊 <b>STATISTICS</b>\n"
        f"{SEP}\n"
        f"<i>Site {active_index + 1} of {len(sites)}</i>\n\n"
        f"┌─ 🌐 <b>{esc(site.get('shortener_name'))}</b>\n"
        f"│  🔗 <code>{esc(site.get('shortener_domain'))}</code>\n"
        "├─ 📈 <b>DATA</b>\n"
        f"│  Total calls        {human_int(total)}\n"
        f"│  ✅ Successful      {human_int(good)}\n"
        f"│  ❌ Failed          {human_int(failed)}\n"
        f"│  🎯 Success rate    {percent(good, total)}\n"
        "└─ 🕐 <b>LAST ACTIVITY</b>\n"
        f"   {fmt_dt(last_activity, 'No calls yet')}\n\n"
        f"{SEP}\n"
        "<i>Switch sites with the buttons below.</i>"
    )

    rows: list[list[tuple[str, str]]] = []
    nav: list[tuple[str, str]] = []
    if active_index > 0:
        nav.append(("◀️ Prev", f"stat:go:{active_index - 1}"))
    if active_index < len(sites) - 1:
        nav.append(("Next ▶️", f"stat:go:{active_index + 1}"))
    if nav:
        rows.append(nav)
    for index, item in enumerate(sites):
        mark = "• " if index == active_index else ""
        rows.append([(f"{mark}{item.get('shortener_name')}", f"stat:go:{index}")])
    rows.append([("🏠 Back to Dashboard", "m:home")])
    return text, kb(rows)


def history_page(items: list[dict], page: int, pages: int, total: int) -> tuple[str, InlineKeyboardMarkup]:
    header = [
        "🕐 <b>HISTORY</b>\n",
        SEP,
        f"<i>Page {page}/{pages} · {human_int(total)} protected link{'s' if total != 1 else ''}</i>",
    ]
    if not items:
        text = (
            "\n".join(header)
            + "\n\n┌─ 📭 <b>No links yet</b>\n"
            "└─ Your first protected link will appear here\n\n"
            "<i>POST to your site's web URL with your API key to create one.</i>"
        )
        return text, kb([[("🏠 Back to Dashboard", "m:home")]])

    names = {item.get("our_api_key"): item.get("shortener_name", "") for item in items}
    lines = ["\n".join(header)]
    for index, item in enumerate(items, start=1):
        site = esc(names.get(item.get("our_api_key")) or "site")
        when = fmt_dt(item.get("timestamp"))
        short = item.get("shortened_url") or ""
        original = clip(item.get("original_url"), 46)
        lines.append(
            f"\n<b>{index}.</b> 🌐 {site} · <i>{when}</i>\n"
            f"   🔗 <a href=\"{esc(short)}\">{esc(clip(short, 52))}</a>\n"
            f"   ↩️ <code>{esc(original)}</code>"
        )
    text = "\n".join(lines)

    rows: list[list[tuple[str, str]]] = []
    nav: list[tuple[str, str]] = []
    if page > 1:
        nav.append(("◀️ Newer", f"h:page:{page - 1}"))
    if page < pages:
        nav.append(("Older ▶️", f"h:page:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([("🏠 Back to Dashboard", "m:home")])
    return text, kb(rows)


def logs_page(items: list[dict], page: int, pages: int, total: int, names: dict[str, str]) -> tuple[str, InlineKeyboardMarkup]:
    header = [
        "📋 <b>CALL LOGS</b>\n",
        SEP,
        f"<i>Page {page}/{pages} · {human_int(total)} entr{'ies' if total != 1 else 'y'}</i>",
    ]
    if not items:
        text = (
            "\n".join(header)
            + "\n\n┌─ 📭 <b>No calls logged yet</b>\n"
            "└─ Every request to your API is recorded here\n\n"
            "<i>Successes and failures both, with the reason.</i>"
        )
        return text, kb([[("🏠 Back to Dashboard", "m:home")]])

    lines = ["\n".join(header)]
    for item in items:
        ok = item.get("status") == "success"
        icon = "✅" if ok else "❌"
        site = esc(names.get(item.get("our_api_key")) or "site")
        when = fmt_dt(item.get("timestamp"))
        lines.append(f"\n{icon} <b>{site}</b> · <i>{when}</i>")
        if ok:
            short = item.get("shortened_url") or ""
            lines.append(f"   🔗 <a href=\"{esc(short)}\">{esc(clip(short, 52))}</a>")
        else:
            reason = item.get("error_message") or "Unknown error"
            lines.append(f"   ✖ <code>{esc(clip(reason, 130))}</code>")
        lines.append(f"   ↩️ <code>{esc(clip(item.get('original_url'), 46))}</code>")

    text = "\n".join(lines)
    rows: list[list[tuple[str, str]]] = []
    nav: list[tuple[str, str]] = []
    if page > 1:
        nav.append(("◀️ Newer", f"l:page:{page - 1}"))
    if page < pages:
        nav.append(("Older ▶️", f"l:page:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([("🏠 Back to Dashboard", "m:home")])
    return text, kb(rows)


# ---------------------------------------------------------------------------
# Security / Settings
# ---------------------------------------------------------------------------

_POLICY_COPY = {
    "nav_only": ("Navigation only", "a return must come from the shortener page or a real navigation"),
    "strict": ("Strict", "every return must carry an approved referer"),
    "legacy": ("Legacy", "older referer rules; the dwell floor still applies"),
}


def security(status: dict | None) -> tuple[str, InlineKeyboardMarkup]:
    if not status:
        text = (
            "🛡️ <b>SECURITY</b>\n"
            f"{SEP}\n\n"
            "┌─ ⚠️ <b>Protection layer unreachable</b>\n"
            "│  We could not read the live Worker status.\n"
            "└─ Links already created keep working.\n\n"
            f"{SEP}\n"
            "<i>Try again in a moment. If this persists, the Worker may be "
            "redeploying.</i>"
        )
        return text, kb([[("🔄 Refresh", "m:security")], [("🏠 Back to Dashboard", "m:home")]])

    policy = status.get("return_policy", "nav_only")
    policy_label, policy_hint = _POLICY_COPY.get(policy, (policy, "custom policy"))
    turnstile_on = bool(status.get("turnstile"))
    dwell = status.get("min_dwell_seconds", 8)
    no_referer = status.get("return_no_referer", "deny")
    wait = status.get("landing_wait_seconds", 15)
    token_ttl = status.get("token_ttl_seconds", 90)
    grant_ttl = status.get("grant_ttl_minutes", 60)
    active_links = status.get("active_links", 0)

    text = (
        "🛡️ <b>SECURITY</b>\n"
        f"{SEP}\n"
        "<i>Live values from the Cloudflare Worker</i>\n\n"
        "┌─ 🧱 <b>PROTECTION LAYER</b>\n"
        "│  Status            ✅ Online\n"
        f"│  Return policy     <b>{esc(policy_label)}</b>\n"
        f"│  Turnstile         {'✅ On' if turnstile_on else '⚠️ Off'}\n"
        f"│  Dwell floor       <b>{esc(dwell)}s</b>\n"
        f"└─ No-referer return {'allow' if no_referer == 'allow' else 'deny'}\n\n"
        "┌─ ⚙️ <b>GATE TIMING</b>\n"
        f"│  Landing wait      {esc(wait)}s\n"
        f"│  Return token      {esc(token_ttl)}s\n"
        f"└─ Grant lifetime    {esc(grant_ttl)} min\n\n"
        "┌─ 📈 <b>NOW</b>\n"
        f"└─ {human_int(active_links)} active protected link{'s' if active_links != 1 else ''}\n\n"
        f"{SEP}\n"
        f"<i>{esc(policy_hint)}.</i>"
    )
    return text, kb([[("🔄 Refresh", "m:security")], [("🏠 Back to Dashboard", "m:home")]])


def settings_screen(prefs: dict) -> tuple[str, InlineKeyboardMarkup]:
    notifications = bool(prefs.get("notifications", True))
    provider = prefs.get("default_provider", "auto")
    provider_label = "Auto-detect" if provider == "auto" else label_for(provider)

    text = (
        "⚙️ <b>SETTINGS</b>\n"
        f"{SEP}\n"
        "<i>Saved to your account immediately.</i>\n\n"
        "┌─ 🔔 <b>NOTIFICATIONS</b>\n"
        f"│  {('✅ On' if notifications else '❌ Off')} — "
        f"{'a note when a call fails' if notifications else 'silent'}\n"
        "├─ 🧩 <b>DEFAULT PROVIDER</b>\n"
        f"│  {esc(provider_label)}\n"
        "└─ 🔐 <b>API KEYS</b>\n"
        "   Managed per site under 🌐 Sites\n\n"
        f"{SEP}\n"
        "<i>The default provider pre-selects the adapter when a domain "
        "cannot be auto-detected.</i>"
    )
    rows = [
        [(f"🔔 Notifications: {'On' if notifications else 'Off'}", "set:notifications")],
        [(f"🧩 Provider: {provider_label}", "set:provider")],
        [("🏠 Back to Dashboard", "m:home")],
    ]
    return text, kb(rows)


def next_provider(current: str) -> str:
    """Cycle auto -> each provider -> auto."""
    order = ["auto", *PROVIDER_ORDER]
    try:
        index = order.index(current)
    except ValueError:
        index = 0
    return order[(index + 1) % len(order)]


# ---------------------------------------------------------------------------
# Add-shortener flow
# ---------------------------------------------------------------------------


def add_domain_prompt() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "➕ <b>ADD A SHORTENER</b>\n"
        f"{SEP}\n"
        "<i>Step 1 of 3 · 🌐 Domain</i>\n\n"
        "Send me your shortener's address, for example:\n"
        "<code>arolinks.com</code>\n\n"
        f"{SEP}\n"
        "<i>Nothing is saved until we create a real test link.</i>"
    )
    return text, kb([[("✖️ Cancel", "add:cancel")]])


def add_key_prompt(domain: str, provider_label: str, generic: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    hint = ""
    if generic:
        hint = (
            "\n<i>New domain: the key is tested against the standard shortener API "
            "(<code>GET /api?api=…&amp;url=…&amp;format=json</code>).</i>"
        )
    elif provider_label.lower() == "liteshort":
        hint = "\n<i>Liteshort: send <code>username:password</code> if your instance asks for both.</i>"
    text = (
        "🔑 <b>API KEY</b>\n"
        f"{SEP}\n"
        "<i>Step 2 of 3 · 🔐 Credentials</i>\n\n"
        f"Send the API key from your <b>{esc(provider_label)}</b> dashboard "
        f"for <code>{esc(domain)}</code>.\n"
        f"{hint}\n"
        "🔒 It is encrypted before it touches our database and never shown "
        "again — only a hint.\n\n"
        f"{SEP}\n"
        "<i>Send /cancel at any time to stop.</i>"
    )
    return text, kb([[("✖️ Cancel", "add:cancel")]])


def add_provider_prompt(domain: str) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[tuple[str, str]]] = []
    pair: list[tuple[str, str]] = []
    for name in PROVIDER_ORDER:
        pair.append((PROVIDERS[name].label, f"add:provider:{name}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([("✖️ Cancel", "add:cancel")])
    text = (
        "🧩 <b>WHICH PROVIDER?</b>\n"
        f"{SEP}\n"
        f"We could not recognise <code>{esc(domain)}</code> automatically.\n\n"
        "Pick the shortener it runs on:\n"
        "<i>Liteshort is the self-hosted one — any domain can be running it.</i>"
    )
    return text, kb(rows)


def validating(domain: str, provider_label: str) -> str:
    return (
        "⏳ <b>Validating your credentials…</b>\n"
        f"{SEP}\n\n"
        f"┌─ 🌐 <code>{esc(domain)}</code>\n"
        f"├─ 🧩 {esc(provider_label)}\n"
        "└─ 🔬 creating a live test link\n\n"
        "<i>This usually takes a second or two.</i>"
    )


def add_success(site: dict) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "✅ <b>SITE CONNECTED</b>\n"
        f"{SEP}\n\n"
        f"┌─ 🌐 <b>{esc(site.get('shortener_name'))}</b>\n"
        f"│  <code>{esc(site.get('shortener_domain'))}</code>\n"
        "├─ 🔗 <b>WEB URL</b>\n"
        f"│  <code>{esc(site.get('our_web_url'))}</code>\n"
        "├─ 🔑 <b>API KEY</b>\n"
        f"│  <code>{esc(site.get('our_api_key'))}</code>\n"
        f"└─ 🕐 added {fmt_dt(site.get('added_at'))}\n\n"
        "🧪 <i>Verified with a live test link — the site is ready.</i>\n\n"
        f"{SEP}\n"
        "Send a POST with <code>X-API-Key</code> to the web URL above to "
        "create protected links."
    )
    key = site.get("our_api_key")
    return text, kb(
        [
            [("🧑‍💻 Developer API", f"s:open:{key}")],
            [("🌐 My Sites", "m:sites"), ("🏠 Dashboard", "m:home")],
        ]
    )


def add_failure(domain: str, provider_label: str, reason: str) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "❌ <b>COULD NOT CONNECT</b>\n"
        f"{SEP}\n\n"
        f"┌─ 🌐 <code>{esc(domain)}</code>\n"
        f"└─ 🧩 {esc(provider_label)}\n\n"
        f"✖ {esc(reason)}\n\n"
        "💾 <i>Nothing was saved.</i>\n\n"
        f"{SEP}\n"
        "Fix the key or domain, then try again — or /cancel."
    )
    return text, kb([[("🔁 Try again", "add:retry")], [("✖️ Cancel", "add:cancel")]])


def add_verify_failure(domain: str, provider_message: str | None) -> tuple[str, InlineKeyboardMarkup]:
    """The generic probe could not confirm the domain speaks the family format."""
    if provider_message:
        detail = f"✖ {esc(provider_message)}\n"
    else:
        detail = (
            "✖ <b>Could not verify this domain.</b>\n"
            "Make sure it uses the standard shortener API format "
            "(<code>GET /api?api=…&amp;url=…&amp;format=json</code>).\n"
        )
    text = (
        "❌ <b>COULD NOT VERIFY THIS DOMAIN</b>\n"
        f"{SEP}\n\n"
        f"🌐 <code>{esc(domain)}</code> · 🧩 {esc(PROVIDERS['generic'].label)}\n\n"
        f"{detail}\n"
        "💾 <i>Nothing was saved.</i>\n\n"
        f"{SEP}\n"
        "Fix the key and retry, or pick a provider yourself."
    )
    return text, kb(
        [
            [("🔁 Try again", "add:retry"), ("🧩 Choose provider", "add:providers")],
            [("✖️ Cancel", "add:cancel")],
        ]
    )


def add_duplicate(domain: str) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "⚠️ <b>ALREADY ADDED</b>\n"
        f"{SEP}\n\n"
        f"<code>{esc(domain)}</code> is already connected to your account.\n\n"
        "Open it from your site list to see its API credentials, or add a "
        "different domain."
    )
    return text, kb([[("🌐 My Sites", "m:sites")], [("➕ Add another", "add:new")], [("🏠 Dashboard", "m:home")]])


def add_unsupported(domain: str) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🚫 <b>NOT SUPPORTED (YET)</b>\n"
        f"{SEP}\n\n"
        f"<code>{esc(domain)}</code> is not a shortener we can protect right now.\n\n"
        "Supported providers:\n"
        + "\n".join(f"• {PROVIDERS[name].label}" for name in PROVIDER_ORDER)
        + f"\n\n{SEP}\n"
        "💾 <i>Nothing was saved.</i>"
    )
    return text, kb([[("➕ Try another", "add:new")], [("🏠 Dashboard", "m:home")]])


def cancelled() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "✖️ <b>Cancelled</b>\n"
        f"{SEP}\n\n"
        "Nothing was saved. You can start again whenever you like."
    )
    return text, kb([[("➕ Add Shortener", "add:new")], [("🏠 Dashboard", "m:home")]])


def need_private_chat() -> str:
    return (
        "🔒 <b>PRIVATE CHAT ONLY</b>\n"
        f"{SEP}\n\n"
        "Open a direct chat with me to manage your sites — API keys should "
        "never be sent in a group."
    )


def unknown_command() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🤔 <b>I did not catch that</b>\n"
        f"{SEP}\n\n"
        "Use the buttons below, or /help for the full guide."
    )
    return text, main_menu()


def error_screen(reference: str = "") -> tuple[str, InlineKeyboardMarkup]:
    suffix = f"\n<code>{esc(reference)}</code>" if reference else ""
    text = (
        "💥 <b>SOMETHING BROKE</b>\n"
        f"{SEP}\n\n"
        "That step failed unexpectedly. Nothing was changed.\n"
        "Try again — if it keeps happening, the logs will have the reason."
        f"{suffix}"
    )
    return text, kb([[("🏠 Dashboard", "m:home")]])


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------


def admin_dashboard(users: int, sites: int, calls: int, ok: int) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🛠 <b>ADMIN</b>\n"
        f"{SEP}\n\n"
        "┌─ 👥 <b>PLATFORM</b>\n"
        f"│  Users            {human_int(users)}\n"
        f"│  Sites            {human_int(sites)}\n"
        "├─ 📈 <b>TRAFFIC</b>\n"
        f"│  Calls (all time) {human_int(calls)}\n"
        f"│  Successful       {human_int(ok)} · {percent(ok, calls)}\n"
        "└─ 🧾 <b>COMMANDS</b>\n"
        "   /users · /usersites &lt;id&gt;\n"
        "   /removesite &lt;id&gt; &lt;key&gt; · /removeuser &lt;id&gt;\n"
        "   /stats"
    )
    return text, kb(
        [
            [("👥 Users", "adm:users:1"), ("📈 Global stats", "adm:stats")],
            [("🏠 Dashboard", "m:home")],
        ]
    )


def admin_users(users: list[dict], page: int, pages: int, total: int, counts: dict[int, int]) -> tuple[str, InlineKeyboardMarkup]:
    header = [
        "👥 <b>USERS</b>\n",
        SEP,
        f"<i>Page {page}/{pages} · {human_int(total)} registered</i>",
    ]
    if not users:
        return "\n".join(header) + "\n\n📭 No users yet.", kb([[("🛠 Admin", "adm:home")]])

    lines = ["\n".join(header)]
    for index, user in enumerate(users, start=(page - 1) * 10 + 1):
        name = user.get("full_name") or user.get("username") or "unnamed"
        handle = f"@{user.get('username')}" if user.get("username") else "no username"
        lines.append(
            f"\n<b>{index}.</b> {esc(name)} <i>({esc(handle)})</i>\n"
            f"   🆔 <code>{user.get('user_id')}</code>\n"
            f"   🌐 {counts.get(int(user.get('user_id', 0)), 0)} site(s) · "
            f"joined {fmt_dt(user.get('joined_at'))}"
        )
    text = "\n".join(lines)

    rows: list[list[tuple[str, str]]] = []
    nav: list[tuple[str, str]] = []
    if page > 1:
        nav.append(("◀️ Prev", f"adm:users:{page - 1}"))
    if page < pages:
        nav.append(("Next ▶️", f"adm:users:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([("🛠 Admin", "adm:home")])
    return text, kb(rows)


def admin_user_sites(user: dict, sites: list[dict]) -> tuple[str, InlineKeyboardMarkup]:
    name = user.get("full_name") or user.get("username") or "unnamed"
    header = (
        "🌐 <b>USER SITES</b>\n"
        f"{SEP}\n"
        f"👤 {esc(name)} · <code>{user.get('user_id')}</code>\n"
    )
    if not sites:
        return header + "\n📭 This user has no sites.", kb([[("👥 Users", "adm:users:1")]])

    lines = [header]
    for site in sites:
        lines.append(
            f"\n┌─ <b>{esc(site.get('shortener_name'))}</b>\n"
            f"│  🔗 <code>{esc(site.get('shortener_domain'))}</code>\n"
            f"│  🔑 <code>{esc(site.get('our_api_key'))}</code>\n"
            f"│  📈 {human_int(site.get('total_calls'))} calls\n"
            f"└─ 🕐 {fmt_dt(site.get('added_at'))}"
        )
    lines.append(f"\n{SEP}\n<i>/removesite {user.get('user_id')} &lt;key&gt; to remove one.</i>")
    return "\n".join(lines), kb([[("👥 Users", "adm:users:1")], [("🛠 Admin", "adm:home")]])


def admin_confirm_removesite(user: dict, site: dict) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "⚠️ <b>REMOVE SITE?</b>\n"
        f"{SEP}\n\n"
        f"┌─ 👤 <code>{user.get('user_id')}</code> "
        f"{esc(user.get('full_name') or user.get('username') or '')}\n"
        f"├─ 🌐 {esc(site.get('shortener_name'))} · <code>{esc(site.get('shortener_domain'))}</code>\n"
        f"├─ 🔑 <code>{esc(site.get('our_api_key'))}</code>\n"
        f"└─ 📈 {human_int(site.get('total_calls'))} calls · added {fmt_dt(site.get('added_at'))}\n\n"
        "This deletes the site, its API key and it stops working immediately.\n"
        "<b>This cannot be undone.</b>"
    )
    return text, kb(
        [
            [("🗑 Yes, remove it", f"adm:rms:{user.get('user_id')}:{site.get('our_api_key')}")],
            [("✖️ Cancel", "adm:home")],
        ]
    )


def admin_confirm_removeuser(user: dict, sites: int, calls: int) -> tuple[str, InlineKeyboardMarkup]:
    name = user.get("full_name") or user.get("username") or "unnamed"
    text = (
        "⚠️ <b>DELETE USER?</b>\n"
        f"{SEP}\n\n"
        f"┌─ 👤 {esc(name)} "
        f"{('@' + esc(user.get('username'))) if user.get('username') else ''}\n"
        f"├─ 🆔 <code>{user.get('user_id')}</code>\n"
        f"├─ 🌐 {sites} site(s)\n"
        f"├─ 📈 {human_int(calls)} logged calls\n"
        f"└─ 🕐 joined {fmt_dt(user.get('joined_at'))}\n\n"
        "Deleting removes the user, every site and every API key they own.\n"
        "<b>This cannot be undone.</b>"
    )
    return text, kb(
        [
            [("🗑 Yes, delete everything", f"adm:rmu:{user.get('user_id')}")],
            [("✖️ Cancel", "adm:home")],
        ]
    )


def admin_done(what: str) -> tuple[str, InlineKeyboardMarkup]:
    text = f"✅ <b>DONE</b>\n{SEP}\n\n{esc(what)}\n\n<i>The change is live.</i>"
    return text, kb([[("🛠 Admin", "adm:home")]])


def admin_denied() -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🔒 <b>NOT AVAILABLE</b>\n"
        f"{SEP}\n\n"
        "That command is for the bot owner only.\n"
        "Nothing was changed."
    )
    return text, kb([[("🏠 Dashboard", "m:home")]])


def admin_usage() -> str:
    return (
        "🛠 <b>ADMIN COMMANDS</b>\n"
        f"{SEP}\n\n"
        "/users — paginated user list\n"
        "/usersites &lt;user_id&gt; — a user's sites\n"
        "/removesite &lt;user_id&gt; &lt;api_key&gt; — remove one site\n"
        "/removeuser &lt;user_id&gt; — delete a user and their sites\n"
        "/stats — global numbers"
    )


def admin_stats(users: int, sites: int, calls_today: int, calls_all: int, ok_all: int) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "📈 <b>GLOBAL STATS</b>\n"
        f"{SEP}\n\n"
        "┌─ 👥 <b>USERS &amp; SITES</b>\n"
        f"│  Users              {human_int(users)}\n"
        f"│  Sites              {human_int(sites)}\n"
        "├─ 📊 <b>CALLS</b>\n"
        f"│  Today              {human_int(calls_today)}\n"
        f"│  All time           {human_int(calls_all)}\n"
        f"│  Successful         {human_int(ok_all)}\n"
        "└─ 🎯 <b>SUCCESS RATE</b>\n"
        f"   {percent(ok_all, calls_all)}\n\n"
        f"{SEP}\n"
        "<i>Counts come straight from MongoDB.</i>"
    )
    return text, kb([[("🛠 Admin", "adm:home")], [("🏠 Dashboard", "m:home")]])
