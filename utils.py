"""Small shared helpers: env access, escaping, key generation, URL checks, HTTP client.

Everything here is synchronous except :func:`make_http_client`; the HTTP client
factory is the single seam the test-suite uses to mock provider/Worker traffic.
"""

from __future__ import annotations

import base64
import hashlib
import html
import logging
import os
import re
import secrets
import string
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger("avbypass")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_DEFAULTS = {
    "BOT_TOKEN": "",
    "WEBHOOK_SECRET": "",
    "MONGO_URI": "",
    "MONGO_DB_NAME": "avbypass_bot",
    "CF_WORKER_URL": "",
    "CF_WORKER_SECRET": "",
    "OWNER_ID": "0",
    "OUR_WEB_URL": "",
    "API_KEY_PREFIX": "av_botz_",
    "SECRET_KEY": "",
    "REQUEST_TIMEOUT_SECONDS": "15",
}


def cfg(name: str, default: str | None = None) -> str:
    """Read a configuration value from the environment (with a sane default)."""
    if name in os.environ and os.environ[name] != "":
        return os.environ[name]
    if default is not None:
        return default
    return _DEFAULTS.get(name, "")


def cfg_int(name: str, default: int) -> int:
    try:
        return int(cfg(name, str(default)))
    except (TypeError, ValueError):
        return default


def api_key_prefix() -> str:
    return cfg("API_KEY_PREFIX", "av_botz_")


def owner_id() -> int:
    try:
        return int(cfg("OWNER_ID", "0"))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------


def esc(value: object) -> str:
    """Escape user-controlled text for Telegram's HTML parse mode."""
    if value is None:
        return ""
    return html.escape(str(value), quote=False)


def clip(text: object, limit: int = 48) -> str:
    """Shorten a string for display, keeping it readable in one line."""
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def fmt_dt(value: datetime | None, fallback: str = "—") -> str:
    """Format a UTC datetime the way the bot shows timestamps."""
    if not isinstance(value, datetime):
        return fallback
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%d %b %Y · %H:%M UTC")


def human_int(value: object) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"


def percent(part: int, total: int) -> str:
    if not total:
        return "0%"
    return f"{(part * 100.0 / total):.1f}%"


# ---------------------------------------------------------------------------
# Keys, secrets, hashes
# ---------------------------------------------------------------------------


def gen_our_api_key(prefix: str | None = None) -> str:
    """Generate a customer API key such as ``av_botz_9f2K...``."""
    prefix = api_key_prefix() if prefix is None else prefix
    alphabet = string.ascii_letters + string.digits
    body = "".join(secrets.choice(alphabet) for _ in range(24))
    return f"{prefix}{body}"


def mask_secret(secret: str, keep: int = 4) -> str:
    """Return a non-reversible-looking hint such as ``d068…fa3e``."""
    if not secret:
        return "—"
    if len(secret) <= keep * 2:
        return "•" * 8
    return f"{secret[:keep]}…{secret[-keep:]}"


def derive_fernet_key(secret: str) -> bytes:
    """Turn any passphrase into a deterministic Fernet key (sha256 -> urlsafe b64)."""
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _secret_value() -> str:
    return cfg("SECRET_KEY").strip()


def _raw_fernet(secret: str) -> Fernet | None:
    """The key exactly as configured, or None when it is not a Fernet key."""
    if not secret:
        return None
    try:
        return Fernet(secret.encode())
    except (ValueError, TypeError):
        return None


_derived_warned = False


def _warn_derived_once() -> None:
    global _derived_warned
    if _derived_warned:
        return
    _derived_warned = True
    log.warning(
        "SECRET_KEY is a passphrase; derived a Fernet key with sha256 — "
        "set a real Fernet key to silence this"
    )


def secret_key_mode() -> str:
    """'fernet' | 'derived' | 'missing' — never returns or logs the secret itself."""
    secret = _secret_value()
    if not secret:
        return "missing"
    return "fernet" if _raw_fernet(secret) else "derived"


def log_secret_key_status() -> str:
    """Startup check: one short, secret-free line describing SECRET_KEY."""
    mode = secret_key_mode()
    if mode == "missing":
        log.warning("SECRET_KEY is not set — shortener API keys cannot be encrypted yet")
    elif mode == "derived":
        global _derived_warned
        _derived_warned = True
        log.warning("SECRET_KEY is a passphrase; derived a Fernet key")
    else:
        log.info("SECRET_KEY is a valid Fernet key")
    return mode


def _fernet_for_encrypt() -> Fernet:
    secret = _secret_value()
    if not secret:
        raise RuntimeError(
            "SECRET_KEY is not set. Generate one with: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    raw = _raw_fernet(secret)
    if raw is not None:
        return raw
    _warn_derived_once()
    return Fernet(derive_fernet_key(secret))


def _fernet_candidates() -> list[Fernet]:
    """Every key we may have written with: the raw one (if valid), then the derived one."""
    secret = _secret_value()
    if not secret:
        raise RuntimeError("SECRET_KEY is not set — stored shortener keys cannot be decrypted")
    candidates: list[Fernet] = []
    raw = _raw_fernet(secret)
    if raw is not None:
        candidates.append(raw)
    candidates.append(Fernet(derive_fernet_key(secret)))
    return candidates


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a shortener API key for storage (Fernet, authenticated)."""
    return _fernet_for_encrypt().encrypt(plaintext.encode()).decode()


def decrypt_secret(ciphertext: str) -> str:
    """Decrypt a stored shortener API key. Raises RuntimeError when unusable."""
    last_error: Exception | None = None
    for fernet in _fernet_candidates():
        try:
            return fernet.decrypt(str(ciphertext).encode()).decode()
        except (InvalidToken, AttributeError, ValueError) as exc:
            last_error = exc
    raise RuntimeError(
        "Stored shortener key cannot be decrypted (SECRET_KEY changed?) — re-add the site"
    ) from last_error


# ---------------------------------------------------------------------------
# URLs and time
# ---------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def random_test_url() -> str:
    """A disposable URL used to prove a provider key works before we save it."""
    return f"https://example.com/av-check-{secrets.token_hex(5)}"


def normalize_domain(raw: str) -> str:
    """Turn ``https://www.Example.com/foo`` into ``example.com``."""
    if not raw:
        return ""
    text = raw.strip().lower()
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", text, flags=re.I)
    text = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    text = text.split("@")[-1].split(":", 1)[0]
    text = text.strip(".")
    if text.startswith("www."):
        text = text[4:]
    if not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", text):
        return ""
    return text


def is_valid_http_url(raw: str) -> bool:
    if not isinstance(raw, str) or not raw or len(raw) > 4000:
        return False
    if any(ch.isspace() for ch in raw):
        return False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.netloc or "." not in parsed.netloc.split(":")[0]:
        return False
    return True


def host_of(url: str) -> str:
    try:
        return normalize_domain(urlparse(url).netloc)
    except ValueError:
        return ""


# ---------------------------------------------------------------------------
# HTTP client factory (single test seam)
# ---------------------------------------------------------------------------

_http_transport: httpx.AsyncBaseTransport | None = None


def set_http_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Install a mock transport for every outbound HTTP call (tests)."""
    global _http_transport
    _http_transport = transport


def make_http_client(timeout: float | None = None) -> httpx.AsyncClient:
    seconds = timeout if timeout is not None else float(cfg_int("REQUEST_TIMEOUT_SECONDS", 15))
    return httpx.AsyncClient(
        transport=_http_transport,
        timeout=httpx.Timeout(seconds, connect=min(8.0, seconds)),
        follow_redirects=False,
        headers={"User-Agent": "AVBypassBot/1.0 (+https://t.me/)"},
    )


def safe_int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def clamp_page(page: object, pages: int) -> int:
    """Clamp a 1-based page number into ``1..pages``."""
    pages = max(1, pages)
    value = safe_int(page, 1)
    if value < 1:
        return 1
    if value > pages:
        return pages
    return value


def split_pages(total: int, per_page: int) -> int:
    if per_page <= 0:
        return 1
    return max(1, (total + per_page - 1) // per_page)


def days_ago(days: int) -> datetime:
    return utcnow() - timedelta(days=days)
