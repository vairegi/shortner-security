-- AV Bypass Worker — Cloudflare D1 schema (v1.0)
-- The Worker also applies this DDL itself on first request (ensureSchema), so
-- running this file by hand is optional; it exists for `wrangler d1 execute`.
--
-- Upgrade style: every statement is CREATE ... IF NOT EXISTS, and the Worker
-- checks PRAGMA table_info before adding later columns (see UPGRADES in
-- worker.js) so an existing 1.0 database picks up new columns without a reset.

CREATE TABLE IF NOT EXISTS links (
  slug         TEXT PRIMARY KEY,
  destination  TEXT NOT NULL,              -- the provider's short link
  grant_slug   TEXT NOT NULL,
  created_at   INTEGER NOT NULL,           -- epoch ms
  expires_at   INTEGER,
  hits         INTEGER NOT NULL DEFAULT 0,
  active       INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS sessions (
  id            TEXT PRIMARY KEY,
  slug          TEXT NOT NULL,
  token         TEXT NOT NULL,
  ua_hash       TEXT NOT NULL,
  turnstile_ok  INTEGER NOT NULL DEFAULT 0,
  ip            TEXT,
  created_at    INTEGER NOT NULL,
  expires_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS claims (
  token        TEXT PRIMARY KEY,
  session_id   TEXT NOT NULL,
  slug         TEXT NOT NULL,
  grant_slug   TEXT NOT NULL,
  created_at   INTEGER NOT NULL,
  expires_at   INTEGER NOT NULL,
  used_at      INTEGER,
  departed_at  INTEGER
);

CREATE TABLE IF NOT EXISTS grants (
  slug              TEXT PRIMARY KEY,
  final_destination TEXT NOT NULL,
  token             TEXT NOT NULL,
  session_id        TEXT,
  ref_hosts         TEXT NOT NULL DEFAULT '[]',
  created_at        INTEGER NOT NULL,
  expires_at        INTEGER NOT NULL,
  used              INTEGER NOT NULL DEFAULT 0,
  departed_at       INTEGER,
  released_at       INTEGER,
  released_ip       TEXT,
  release_site      TEXT,
  deny_count        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ref_hosts (
  grant_slug  TEXT NOT NULL,
  host        TEXT NOT NULL,
  PRIMARY KEY (grant_slug, host)
);

CREATE TABLE IF NOT EXISTS rate (
  key           TEXT NOT NULL,
  window_start  INTEGER NOT NULL,
  count         INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (key, window_start)
);

CREATE TABLE IF NOT EXISTS logs (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  ts         INTEGER NOT NULL,
  slug       TEXT,
  kind       TEXT NOT NULL,          -- grant|protect|claim|finish|finish2_ok|finish2_denied|api_error
  reason     TEXT,
  dwell_ms   INTEGER,
  site       TEXT,                   -- sec-fetch-site
  mode       TEXT,                   -- sec-fetch-mode
  dest       TEXT,                   -- sec-fetch-dest
  ref_host   TEXT,
  ua         TEXT,
  ip         TEXT,
  country    TEXT,
  asn        INTEGER,
  detail     TEXT
);

CREATE INDEX IF NOT EXISTS idx_links_grant   ON links (grant_slug);
CREATE INDEX IF NOT EXISTS idx_links_created ON links (created_at);
CREATE INDEX IF NOT EXISTS idx_sessions_slug ON sessions (slug);
CREATE INDEX IF NOT EXISTS idx_claims_slug   ON claims (slug);
CREATE INDEX IF NOT EXISTS idx_grants_exp    ON grants (expires_at);
CREATE INDEX IF NOT EXISTS idx_logs_ts       ON logs (ts);
CREATE INDEX IF NOT EXISTS idx_logs_slug     ON logs (slug);
CREATE INDEX IF NOT EXISTS idx_rate_window   ON rate (window_start);
