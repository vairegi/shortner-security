"""MongoDB access (motor only — no sync pymongo in any async path).

Collections
-----------
users       one document per Telegram user
shorteners  one document per (user, shortener domain) pair
call_logs   one document per /api/shorten attempt
settings    small key/value store (per-user preferences, runtime flags)

The module keeps a single lazily-initialised client. ``init()`` is called from the
FastAPI lifespan; tests call ``use_client(mongomock_motor client)`` instead.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from pymongo.errors import DuplicateKeyError

from utils import cfg, gen_our_api_key, mask_secret, utcnow

USERS = "users"
SHORTENERS = "shorteners"
CALL_LOGS = "call_logs"
SETTINGS = "settings"

_client = None
_db = None

DEFAULT_USER_SETTINGS: dict[str, Any] = {
    "default_provider": "auto",
    "notifications": True,
}

PAGE_SIZE = 8


class AlreadyExists(Exception):
    """Raised when a (user, domain) pair is added twice."""


def use_client(client, db_name: str | None = None) -> None:
    """Install an already-built client (tests, or a custom connection)."""
    global _client, _db
    _client = client
    _db = client[db_name or cfg("MONGO_DB_NAME", "avbypass_bot")]


async def init(uri: str | None = None, db_name: str | None = None) -> None:
    """Connect to MongoDB and make sure the indexes exist."""
    from motor.motor_asyncio import AsyncIOMotorClient

    uri = uri or cfg("MONGO_URI")
    if not uri:
        raise RuntimeError("MONGO_URI is not set")
    use_client(
        AsyncIOMotorClient(uri, serverSelectionTimeoutMS=8000, tz_aware=True),
        db_name or cfg("MONGO_DB_NAME", "avbypass_bot"),
    )
    await ensure_indexes()


async def close() -> None:
    global _client, _db
    if _client is not None:
        _client.close()
    _client = None
    _db = None


def db():
    if _db is None:
        raise RuntimeError("Database is not initialised — call db.init() first")
    return _db


def col(name: str):
    return db()[name]


async def ensure_indexes() -> None:
    """Create every index the service relies on (idempotent)."""
    await col(USERS).create_index("user_id", unique=True, name="uniq_user")
    await col(SHORTENERS).create_index("our_api_key", unique=True, name="uniq_our_api_key")
    await col(SHORTENERS).create_index(
        [("user_id", 1), ("shortener_domain", 1)],
        unique=True,
        name="uniq_user_domain",
    )
    await col(CALL_LOGS).create_index([("user_id", 1), ("timestamp", -1)], name="user_ts")
    await col(CALL_LOGS).create_index([("our_api_key", 1), ("timestamp", -1)], name="key_ts")
    await col(SETTINGS).create_index("key", unique=True, name="uniq_setting_key")


async def ping() -> bool:
    """A real round trip to Mongo; raises when the server cannot be reached."""
    try:
        await db().command("ping")
        return True
    except Exception:
        # mongomock has no "ping" command but does answer list_collection_names.
        await db().list_collection_names()
        return True


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


async def upsert_user(user_id: int, username: str | None, full_name: str | None) -> tuple[dict, bool]:
    """Register a user on first contact. Returns (document, created)."""
    existing = await col(USERS).find_one({"user_id": int(user_id)})
    if existing:
        updates: dict[str, Any] = {}
        if username and existing.get("username") != username:
            updates["username"] = username
        if full_name and existing.get("full_name") != full_name:
            updates["full_name"] = full_name
        if updates:
            await col(USERS).update_one({"user_id": int(user_id)}, {"$set": updates})
            existing.update(updates)
        return existing, False

    doc = {
        "user_id": int(user_id),
        "username": username or "",
        "full_name": full_name or "",
        "joined_at": utcnow(),
    }
    try:
        await col(USERS).insert_one(dict(doc))
        return doc, True
    except DuplicateKeyError:
        again = await col(USERS).find_one({"user_id": int(user_id)})
        return (again or doc), False


async def get_user(user_id: int) -> dict | None:
    return await col(USERS).find_one({"user_id": int(user_id)})


async def delete_user(user_id: int) -> None:
    await col(USERS).delete_one({"user_id": int(user_id)})
    await col(SHORTENERS).delete_many({"user_id": int(user_id)})
    await col(SETTINGS).delete_one({"key": f"user:{int(user_id)}"})


async def count_users() -> int:
    return await col(USERS).count_documents({})


async def list_users(page: int = 1, per_page: int = 10) -> tuple[list[dict], int]:
    total = await count_users()
    cursor = (
        col(USERS)
        .find({})
        .sort([("joined_at", -1), ("user_id", 1)])
        .skip((max(1, page) - 1) * per_page)
        .limit(per_page)
    )
    return [doc async for doc in cursor], total


# ---------------------------------------------------------------------------
# Shorteners
# ---------------------------------------------------------------------------


async def add_shortener(
    *,
    user_id: int,
    shortener_name: str,
    shortener_domain: str,
    provider_id: str = "",
    shortener_api_key_enc: str,
    shortener_api_key_hint: str,
    our_web_url: str,
    prefix: str | None = None,
) -> dict:
    """Insert a verified shortener with a freshly generated customer key."""
    doc = {
        "user_id": int(user_id),
        "shortener_name": shortener_name,
        "shortener_domain": shortener_domain,
        "provider_id": provider_id or shortener_name.lower(),
        "shortener_api_key": shortener_api_key_enc,
        "shortener_api_key_hint": shortener_api_key_hint,
        "our_api_key": gen_our_api_key(prefix),
        "our_web_url": our_web_url,
        "verified": True,
        "added_at": utcnow(),
        "total_calls": 0,
        "successful_calls": 0,
    }
    for _ in range(5):
        try:
            await col(SHORTENERS).insert_one(dict(doc))
            return doc
        except DuplicateKeyError as exc:
            if "our_api_key" in str(exc) or "uniq_our_api_key" in str(exc):
                doc["our_api_key"] = gen_our_api_key(prefix)  # astronomically unlikely retry
                continue
            raise AlreadyExists(shortener_domain) from exc
    raise AlreadyExists(shortener_domain)


async def find_by_api_key(our_api_key: str) -> dict | None:
    if not our_api_key:
        return None
    return await col(SHORTENERS).find_one({"our_api_key": our_api_key})


async def get_shortener(user_id: int, our_api_key: str) -> dict | None:
    return await col(SHORTENERS).find_one({"user_id": int(user_id), "our_api_key": our_api_key})


async def get_shortener_by_domain(user_id: int, domain: str) -> dict | None:
    return await col(SHORTENERS).find_one({"user_id": int(user_id), "shortener_domain": domain})


async def list_shorteners(user_id: int) -> list[dict]:
    cursor = col(SHORTENERS).find({"user_id": int(user_id)}).sort([("added_at", 1), ("shortener_domain", 1)])
    return [doc async for doc in cursor]


async def delete_shortener(user_id: int, our_api_key: str) -> bool:
    result = await col(SHORTENERS).delete_one({"user_id": int(user_id), "our_api_key": our_api_key})
    return bool(getattr(result, "deleted_count", 0))


async def delete_shortener_by_id(user_id: int, site_id) -> bool:
    """Delete one site by its document _id AND user_id (never by key alone)."""
    result = await col(SHORTENERS).delete_one({"_id": site_id, "user_id": int(user_id)})
    return bool(getattr(result, "deleted_count", 0))


async def delete_user_shorteners(user_id: int) -> int:
    result = await col(SHORTENERS).delete_many({"user_id": int(user_id)})
    return int(getattr(result, "deleted_count", 0))


async def count_shorteners() -> int:
    return await col(SHORTENERS).count_documents({})


async def sites_of_user(user_id: int) -> int:
    return await col(SHORTENERS).count_documents({"user_id": int(user_id)})


async def bump_counters(our_api_key: str, success: bool) -> None:
    update: dict[str, Any] = {"$inc": {"total_calls": 1}}
    if success:
        update["$inc"]["successful_calls"] = 1
    await col(SHORTENERS).update_one({"our_api_key": our_api_key}, update)


# ---------------------------------------------------------------------------
# Call logs
# ---------------------------------------------------------------------------


async def log_call(
    *,
    our_api_key: str,
    user_id: int | None,
    original_url: str,
    shortened_url: str | None,
    status: str,
    error_message: str | None = None,
) -> None:
    await col(CALL_LOGS).insert_one(
        {
            "our_api_key": our_api_key,
            "user_id": int(user_id or 0),
            "original_url": original_url,
            "shortened_url": shortened_url or "",
            "status": status,
            "timestamp": utcnow(),
            "error_message": error_message,
        }
    )


async def list_logs(user_id: int, page: int = 1, per_page: int = PAGE_SIZE) -> tuple[list[dict], int]:
    query = {"user_id": int(user_id)}
    total = await col(CALL_LOGS).count_documents(query)
    cursor = (
        col(CALL_LOGS)
        .find(query)
        .sort([("timestamp", -1)])
        .skip((max(1, page) - 1) * per_page)
        .limit(per_page)
    )
    return [doc async for doc in cursor], total


async def recent_logs_for_keys(keys: Iterable[str], limit: int = 1) -> list[dict]:
    keys = list(keys)
    if not keys:
        return []
    cursor = col(CALL_LOGS).find({"our_api_key": {"$in": keys}}).sort([("timestamp", -1)]).limit(limit)
    return [doc async for doc in cursor]


async def calls_today() -> int:
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return await col(CALL_LOGS).count_documents({"timestamp": {"$gte": start}})


async def calls_total() -> int:
    return await col(CALL_LOGS).count_documents({})


async def calls_success_total() -> int:
    return await col(CALL_LOGS).count_documents({"status": "success"})


async def calls_of_user(user_id: int) -> tuple[int, int]:
    total = await col(CALL_LOGS).count_documents({"user_id": int(user_id)})
    good = await col(CALL_LOGS).count_documents({"user_id": int(user_id), "status": "success"})
    return total, good


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _user_key(user_id: int) -> str:
    return f"user:{int(user_id)}"


async def get_user_settings(user_id: int) -> dict:
    doc = await col(SETTINGS).find_one({"key": _user_key(user_id)})
    values = dict(DEFAULT_USER_SETTINGS)
    if doc and isinstance(doc.get("value"), dict):
        values.update(doc["value"])
    return values


async def set_user_setting(user_id: int, name: str, value: Any) -> dict:
    values = await get_user_settings(user_id)
    values[name] = value
    await col(SETTINGS).update_one(
        {"key": _user_key(user_id)},
        {"$set": {"key": _user_key(user_id), "value": values, "updated_at": utcnow()}},
        upsert=True,
    )
    return values


async def get_global_setting(name: str, default: Any = None) -> Any:
    doc = await col(SETTINGS).find_one({"key": f"global:{name}"})
    return doc.get("value") if doc else default


async def set_global_setting(name: str, value: Any) -> None:
    await col(SETTINGS).update_one(
        {"key": f"global:{name}"},
        {"$set": {"key": f"global:{name}", "value": value, "updated_at": utcnow()}},
        upsert=True,
    )


def public_shortener(doc: dict) -> dict:
    """Strip secrets before a shortener document is shown or passed to templates."""
    safe = {k: v for k, v in doc.items() if k != "shortener_api_key"}
    safe.setdefault("shortener_api_key_hint", mask_secret(doc.get("shortener_api_key") or ""))
    return safe


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def user_last_activity(user_id: int) -> datetime | None:
    """Timestamp of the newest call for a user (None when they never called)."""
    doc = await col(CALL_LOGS).find_one({"user_id": int(user_id)}, sort=[("timestamp", -1)])
    return doc.get("timestamp") if doc else None


async def success_logs(user_id: int, page: int = 1, per_page: int = PAGE_SIZE) -> tuple[list[dict], int]:
    query = {"user_id": int(user_id), "status": "success"}
    total = await col(CALL_LOGS).count_documents(query)
    cursor = (
        col(CALL_LOGS)
        .find(query)
        .sort([("timestamp", -1)])
        .skip((max(1, page) - 1) * per_page)
        .limit(per_page)
    )
    return [doc async for doc in cursor], total
