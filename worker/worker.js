/**
 * AV Bypass Worker — anti-bypass link gate (standalone, Cloudflare D1).
 *
 * Public flow
 *   1. Backend  POST /api/grant   {final_url, ref_hosts[]}  -> {grant_slug, finish2_url}
 *   2. Backend  provider.shorten(finish2_url)               -> short_link
 *   3. Backend  POST /api/protect {destination: short_link, grant_slug} -> {public_url}
 *   4. Visitor  GET /<slug>       landing -> Turnstile + wait + lg_s cookie (UA-bound)
 *               POST /api/claim   -> single-use /finish?t= token (90 s)
 *               GET /finish?t=    -> 302 to the provider's short link (records departure)
 *               provider sends the visitor back to /finish2?s=&t=
 *               GET /finish2      -> ordered navProof() table -> 302 final_url
 *
 * Return binding (hardened v1.4 rules, ported from LinkGuard):
 *   app-scheme / non-https referer   hard deny + burn
 *   sec-fetch-site: none             hard deny + burn   (address-bar paste)
 *   not a navigation                 hard deny + burn
 *   dwell < MIN_DWELL_SECONDS        hard deny + burn   (client-independent clock)
 *   approved https referer           pass
 *   referer-less                     pass with cross-site/same-site + navigate/
 *                                    document + dwell when RETURN_NO_REFERER is not
 *                                    set to deny (DEFAULT: allow — shortener
 *                                    providers strip the Referer on the return
 *                                    redirect; set RETURN_NO_REFERER=deny for the
 *                                    strictest policy)
 *                                    (legacy also reads ALLOW_EMPTY_REFERER, but it is
 *                                    never a pass on its own)
 *   fully header-less                always deny, in every policy
 *   a soft denial costs a strike; two strikes burn the grant.
 */

const VERSION = "1.1.0";
const ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
const TURNSTILE_VERIFY = "https://challenges.cloudflare.com/turnstile/v0/siteverify";

/* ------------------------------------------------------------------ */
/* Schema                                                              */
/* ------------------------------------------------------------------ */

const DDL = [
  `CREATE TABLE IF NOT EXISTS links (
    slug TEXT PRIMARY KEY, destination TEXT NOT NULL, grant_slug TEXT NOT NULL,
    created_at INTEGER NOT NULL, expires_at INTEGER, hits INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1)`,
  `CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, slug TEXT NOT NULL, token TEXT NOT NULL, ua_hash TEXT NOT NULL,
    turnstile_ok INTEGER NOT NULL DEFAULT 0, ip TEXT, created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL)`,
  `CREATE TABLE IF NOT EXISTS claims (
    token TEXT PRIMARY KEY, session_id TEXT NOT NULL, slug TEXT NOT NULL, grant_slug TEXT NOT NULL,
    created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, used_at INTEGER, departed_at INTEGER)`,
  `CREATE TABLE IF NOT EXISTS grants (
    slug TEXT PRIMARY KEY, final_destination TEXT NOT NULL, token TEXT NOT NULL, session_id TEXT,
    ref_hosts TEXT NOT NULL DEFAULT '[]', created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0, departed_at INTEGER, released_at INTEGER, released_ip TEXT,
    release_site TEXT, deny_count INTEGER NOT NULL DEFAULT 0)`,
  `CREATE TABLE IF NOT EXISTS ref_hosts (
    grant_slug TEXT NOT NULL, host TEXT NOT NULL, PRIMARY KEY (grant_slug, host))`,
  `CREATE TABLE IF NOT EXISTS rate (
    key TEXT NOT NULL, window_start INTEGER NOT NULL, count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, window_start))`,
  `CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, slug TEXT, kind TEXT NOT NULL,
    reason TEXT, dwell_ms INTEGER, site TEXT, mode TEXT, dest TEXT, ref_host TEXT, ua TEXT,
    ip TEXT, country TEXT, asn INTEGER, detail TEXT)`,
  `CREATE INDEX IF NOT EXISTS idx_links_grant ON links (grant_slug)`,
  `CREATE INDEX IF NOT EXISTS idx_links_created ON links (created_at)`,
  `CREATE INDEX IF NOT EXISTS idx_sessions_slug ON sessions (slug)`,
  `CREATE INDEX IF NOT EXISTS idx_claims_slug ON claims (slug)`,
  `CREATE INDEX IF NOT EXISTS idx_grants_exp ON grants (expires_at)`,
  `CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs (ts)`,
  `CREATE INDEX IF NOT EXISTS idx_logs_slug ON logs (slug)`,
  `CREATE INDEX IF NOT EXISTS idx_rate_window ON rate (window_start)`,
];

// Idempotent upgrades: v1.0 databases gain the v1.4 return-binding columns.
const UPGRADES = [
  { table: "grants", column: "deny_count", ddl: "ALTER TABLE grants ADD COLUMN deny_count INTEGER NOT NULL DEFAULT 0" },
  { table: "grants", column: "departed_at", ddl: "ALTER TABLE grants ADD COLUMN departed_at INTEGER" },
  { table: "grants", column: "released_at", ddl: "ALTER TABLE grants ADD COLUMN released_at INTEGER" },
  { table: "grants", column: "released_ip", ddl: "ALTER TABLE grants ADD COLUMN released_ip TEXT" },
  { table: "grants", column: "release_site", ddl: "ALTER TABLE grants ADD COLUMN release_site TEXT" },
  { table: "grants", column: "token", ddl: "ALTER TABLE grants ADD COLUMN token TEXT NOT NULL DEFAULT ''" },
  { table: "links", column: "hits", ddl: "ALTER TABLE links ADD COLUMN hits INTEGER NOT NULL DEFAULT 0" },
  { table: "links", column: "active", ddl: "ALTER TABLE links ADD COLUMN active INTEGER NOT NULL DEFAULT 1" },
];

let schemaReady = null;

function ensureSchema(env) {
  if (!schemaReady) {
    schemaReady = (async () => {
      for (const statement of DDL) await env.DB.prepare(statement).run();
      for (const upgrade of UPGRADES) await ensureColumn(env, upgrade);
    })().catch((error) => {
      schemaReady = null;
      throw error;
    });
  }
  return schemaReady;
}

async function ensureColumn(env, upgrade) {
  try {
    const info = await env.DB.prepare(`PRAGMA table_info(${upgrade.table})`).all();
    const rows = (info && info.results) || [];
    if (rows.some((row) => row.name === upgrade.column)) return;
  } catch (error) {
    // Some D1 builds restrict PRAGMA; fall through and let ALTER decide.
  }
  try {
    await env.DB.prepare(upgrade.ddl).run();
  } catch (error) {
    // "duplicate column name" means the upgrade already ran: that is success.
  }
}

/* ------------------------------------------------------------------ */
/* Config                                                              */
/* ------------------------------------------------------------------ */

function intEnv(env, name, fallback) {
  const raw = env && env[name];
  const value = Number.parseInt(raw === undefined || raw === null || raw === "" ? fallback : raw, 10);
  return Number.isFinite(value) ? value : fallback;
}

function boolEnv(env, name, fallback) {
  const raw = String((env && env[name]) || "").trim().toLowerCase();
  if (!raw) return fallback;
  return raw === "true" || raw === "1" || raw === "yes" || raw === "allow";
}

/**
 * Three-way switch: `allow`/`true`/`1`/`yes`/`on` -> true, `deny`/`false`/`0`/
 * `no`/`off` -> false (case-insensitive), anything unset or unrecognised ->
 * the fallback. RETURN_NO_REFERER defaults to ALLOW because shortener
 * providers strip the Referer from the return redirect.
 */
function switchEnv(env, name, fallback) {
  const raw = String((env && env[name]) === undefined || (env && env[name]) === null ? "" : env[name])
    .trim()
    .toLowerCase();
  if (!raw) return fallback;
  if (["allow", "true", "1", "yes", "on"].includes(raw)) return true;
  if (["deny", "false", "0", "no", "off"].includes(raw)) return false;
  return fallback;
}

function config(env) {
  const policy = String((env && env.RETURN_POLICY) || "nav_only").trim().toLowerCase();
  return {
    policy: ["legacy", "nav_only", "strict"].includes(policy) ? policy : "nav_only",
    minDwellMs: Math.max(0, intEnv(env, "MIN_DWELL_SECONDS", 8)) * 1000,
    landingWait: Math.max(0, intEnv(env, "LANDING_WAIT_SECONDS", 15)),
    tokenTtlMs: Math.max(10, intEnv(env, "TOKEN_TTL_SECONDS", 90)) * 1000,
    grantTtlMs: Math.max(1, intEnv(env, "GRANT_TTL_MINUTES", 60)) * 60 * 1000,
    sessionTtlMs: 2 * 60 * 60 * 1000,
    returnNoReferer: switchEnv(env, "RETURN_NO_REFERER", true),
    allowEmptyReferer: boolEnv(env, "ALLOW_EMPTY_REFERER", false),
    turnstileOn: Boolean(env && env.TURNSTILE_SITEKEY && env.TURNSTILE_SECRET),
  };
}

function hostnameOf(env, request) {
  const configured = String((env && env.WORKER_HOSTNAME) || "").trim().replace(/\/+$/, "");
  if (configured) return configured.replace(/^https?:\/\//, "");
  try {
    return new URL(request.url).host;
  } catch {
    return "localhost";
  }
}

function baseUrl(env, request) {
  return `https://${hostnameOf(env, request)}`;
}

/* ------------------------------------------------------------------ */
/* Small utilities                                                     */
/* ------------------------------------------------------------------ */

function randId(length) {
  const bytes = new Uint8Array(length);
  crypto.getRandomValues(bytes);
  let out = "";
  for (let i = 0; i < length; i += 1) out += ALPHABET[bytes[i] % ALPHABET.length];
  return out;
}

function esc(value) {
  return String(value === undefined || value === null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function json(payload, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

function page(body, status = 200, extraHeaders = {}) {
  return new Response(body, {
    status,
    headers: {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "no-store",
      "x-robots-tag": "noindex, nofollow",
      ...extraHeaders,
    },
  });
}

async function safeJson(request) {
  try {
    const data = await request.json();
    return data && typeof data === "object" ? data : {};
  } catch {
    return {};
  }
}

async function sha256Hex(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(String(text)));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** Length-constant comparison of two secrets (digest first, then XOR loop). */
async function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  if (!a.length || !b.length) return false;
  const [left, right] = await Promise.all([sha256Hex(a), sha256Hex(b)]);
  let diff = left.length ^ right.length;
  for (let i = 0; i < left.length; i += 1) diff |= left.charCodeAt(i) ^ right.charCodeAt(i);
  return diff === 0;
}

async function hmacHex(env, message) {
  const secret = String((env && env.HMAC_SECRET) || "");
  if (!secret) return null;
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const signature = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(message));
  return [...new Uint8Array(signature)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function grantTokenMessage(slug, expiresAt, nonce) {
  return `grant.${slug}.${expiresAt}.${nonce}`;
}

/** <nonce>.<expiry>.<hmac> — the grant row still stores the exact token for replay checks. */
async function mintGrantToken(env, slug, expiresAt) {
  const nonce = randId(16);
  const signature = await hmacHex(env, grantTokenMessage(slug, expiresAt, nonce));
  if (!signature) return randId(32);
  return `${nonce}.${expiresAt}.${signature}`;
}

async function verifyGrantToken(env, grant, token) {
  if (!token) return false;
  if (!(env && env.HMAC_SECRET)) return timingSafeEqual(token, grant.token);
  const parts = String(token).split(".");
  if (parts.length !== 3) return false;
  const [nonce, expiryRaw, signature] = parts;
  const expiry = Number.parseInt(expiryRaw, 10);
  if (!Number.isFinite(expiry) || expiry !== grant.expires_at) return false;
  const expected = await hmacHex(env, grantTokenMessage(grant.slug, expiry, nonce));
  const signatureOk = expected ? await timingSafeEqual(signature, expected) : false;
  const storedOk = await timingSafeEqual(token, grant.token);
  return signatureOk && storedOk;
}

function readCookie(request, name) {
  const header = request.headers.get("cookie") || "";
  for (const part of header.split(";")) {
    const [key, ...rest] = part.trim().split("=");
    if (key === name) return rest.join("=").trim();
  }
  return null;
}

function cookieHeader(name, value, maxAgeSeconds) {
  return `${name}=${value}; Path=/; Max-Age=${maxAgeSeconds}; HttpOnly; Secure; SameSite=Lax`;
}

function normalizeHost(value) {
  if (!value) return "";
  let host = String(value).trim().toLowerCase();
  host = host.replace(/^[a-z][a-z0-9+.-]*:\/\//, "");
  host = host.split("/")[0].split("?")[0].split("#")[0];
  host = host.split("@").pop().split(":")[0];
  host = host.replace(/^www\./, "").replace(/\.$/, "");
  if (!/^[a-z0-9.-]+$/.test(host) || !host.includes(".")) return "";
  return host;
}

function isHttpUrl(value) {
  if (typeof value !== "string" || value.length > 4000 || /\s/.test(value)) return false;
  try {
    const parsed = new URL(value);
    return (parsed.protocol === "http:" || parsed.protocol === "https:") && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

function requestMeta(request) {
  const cf = (request && request.cf) || {};
  return {
    ua: request.headers.get("user-agent") || "",
    ip: request.headers.get("cf-connecting-ip") || request.headers.get("x-forwarded-for") || "",
    country: cf.country || null,
    asn: cf.asn || null,
  };
}

async function logEvent(env, event) {
  const meta = event.meta || {};
  const ts = Date.now();
  try {
    await env.DB.prepare(
      `INSERT INTO logs (ts, slug, kind, reason, dwell_ms, site, mode, dest, ref_host, ua, ip, country, asn, detail)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
    )
      .bind(
        ts,
        event.slug || null,
        event.kind || "event",
        event.reason || null,
        event.dwell_ms === undefined ? null : event.dwell_ms,
        event.site || null,
        event.mode || null,
        event.dest || null,
        event.ref_host || null,
        meta.ua ? String(meta.ua).slice(0, 300) : null,
        meta.ip || null,
        meta.country || null,
        meta.asn || null,
        event.detail ? String(event.detail).slice(0, 500) : null
      )
      .run();
  } catch (error) {
    console.log("log_failed", error && error.message);
  }
}

/* ------------------------------------------------------------------ */
/* Turnstile                                                           */
/* ------------------------------------------------------------------ */

async function verifyTurnstile(env, token, ip) {
  const secret = (env && env.TURNSTILE_SECRET) || "";
  if (!secret) return { ok: true, skipped: true };
  if (!token) return { ok: false, reason: "missing_token" };
  const form = new URLSearchParams({ secret, response: String(token) });
  if (ip) form.set("remoteip", ip);
  try {
    const response = await fetch(TURNSTILE_VERIFY, { method: "POST", body: form });
    const data = await response.json().catch(() => ({}));
    return { ok: data.success === true, reason: (data["error-codes"] || []).join(",") || "rejected" };
  } catch (error) {
    return { ok: false, reason: "verify_unreachable" };
  }
}

/* ------------------------------------------------------------------ */
/* Rate limiting (fixed window)                                        */
/* ------------------------------------------------------------------ */

async function bumpRate(env, key, windowSeconds, limit) {
  const windowStart = Math.floor(Date.now() / 1000 / windowSeconds) * windowSeconds;
  try {
    await env.DB.prepare(
      `INSERT INTO rate (key, window_start, count) VALUES (?, ?, 1)
       ON CONFLICT(key, window_start) DO UPDATE SET count = count + 1`
    )
      .bind(key, windowStart)
      .run();
    const row = await env.DB.prepare("SELECT count FROM rate WHERE key = ? AND window_start = ?")
      .bind(key, windowStart)
      .first();
    return (row && row.count ? row.count : 0) <= limit;
  } catch (error) {
    // A limiter outage must not lock visitors out.
    return true;
  }
}

/* ------------------------------------------------------------------ */
/* Return binding                                                      */
/* ------------------------------------------------------------------ */

/**
 * Ordered navProof table. Returns {pass, reason, hard, refHost, site, mode, dest}.
 * `hard` means the signal can only come from a scripted/app client -> burn the grant.
 */
function navProof(request, env, allowedHosts, dwellMs) {
  const cfg = config(env);
  const referer = request.headers.get("referer") || "";
  const site = (request.headers.get("sec-fetch-site") || "").toLowerCase();
  const mode = (request.headers.get("sec-fetch-mode") || "").toLowerCase();
  const dest = (request.headers.get("sec-fetch-dest") || "").toLowerCase();
  const hasFetchHeaders = Boolean(site || mode || dest);
  const verdict = {
    pass: false,
    reason: "unclassified",
    hard: false,
    refHost: "",
    site: site || null,
    mode: mode || null,
    dest: dest || null,
    policy: cfg.policy,
    dwellMs,
  };

  // 0. Nothing at all: an app/webview click that never announced itself.
  if (!referer && !hasFetchHeaders) {
    return { ...verdict, reason: "headerless", hard: true };
  }

  // 1. Referer, when present, must be an https page. App schemes are scripted.
  if (referer) {
    let host = "";
    try {
      host = new URL(referer).hostname.toLowerCase().replace(/^www\./, "");
    } catch {
      return { ...verdict, reason: "referer_unparsable", hard: true };
    }
    verdict.refHost = host;
    if (!/^https:\/\//i.test(referer)) {
      return { ...verdict, reason: "referer_not_https", hard: true };
    }
    if (!host) return { ...verdict, reason: "referer_no_host", hard: true };
  }

  // 2. Address-bar paste / typed URL.
  if (site === "none") return { ...verdict, reason: "sec_fetch_none", hard: true };

  // 3. Anything that is not a top-level document navigation is scripted.
  if (mode && mode !== "navigate") return { ...verdict, reason: "not_a_navigation", hard: true };
  if (dest && dest !== "document") return { ...verdict, reason: "not_a_document", hard: true };

  // 4. Dwell floor — measured from the departure WE recorded, not from headers.
  if (typeof dwellMs !== "number" || Number.isNaN(dwellMs)) {
    return { ...verdict, reason: "no_departure", hard: true };
  }
  if (dwellMs < cfg.minDwellMs) return { ...verdict, reason: "dwell_too_short", hard: true };

  // 5. Approved https referer wins.
  if (referer) {
    const approved =
      allowedHosts.includes(verdict.refHost) ||
      allowedHosts.some((h) => verdict.refHost === h || verdict.refHost.endsWith(`.${h}`));
    if (approved) return { ...verdict, pass: true, reason: "referer_allowed" };
    // A provider alias we did not know about: soft deny, logged for observation.
    return { ...verdict, reason: "referer_unknown_host", hard: false };
  }

  // 6. Referer-less return.
  const looksNavigational = (site === "cross-site" || site === "same-site") && (!mode || mode === "navigate") && (!dest || dest === "document");
  if (cfg.policy === "strict") {
    return { ...verdict, reason: "strict_requires_referer", hard: false };
  }
  if (cfg.policy === "nav_only") {
    if (looksNavigational && cfg.returnNoReferer) {
      return { ...verdict, pass: true, reason: "refererless_allowed" };
    }
    return {
      ...verdict,
      reason: looksNavigational ? "refererless_not_allowed" : "refererless_weak_context",
      hard: false,
    };
  }
  // legacy: referer-less navigation is accepted; ALLOW_EMPTY_REFERER widens the
  // accepted fetch-site values but is never sufficient by itself (no headers at
  // all was already denied above).
  if (looksNavigational) return { ...verdict, pass: true, reason: "refererless_legacy" };
  if (cfg.allowEmptyReferer && site === "same-origin" && (!mode || mode === "navigate") && (!dest || dest === "document")) {
    return { ...verdict, pass: true, reason: "refererless_legacy_allow_empty" };
  }
  return { ...verdict, reason: "refererless_weak_context", hard: false };
}

async function strikeGrant(env, slug, hard) {
  if (hard) {
    await env.DB.prepare("UPDATE grants SET used = 1, deny_count = deny_count + 1 WHERE slug = ?").bind(slug).run();
    return;
  }
  await env.DB.prepare("UPDATE grants SET deny_count = deny_count + 1 WHERE slug = ?").bind(slug).run();
  await env.DB.prepare("UPDATE grants SET used = 1 WHERE slug = ? AND deny_count >= 2 AND used = 0").bind(slug).run();
}

/* ------------------------------------------------------------------ */
/* Pages                                                               */
/* ------------------------------------------------------------------ */

const SHELL_CSS = `
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;
 background:radial-gradient(1200px 600px at 50% -10%,#123049 0%,#0a1420 45%,#060b12 100%);
 font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#e8eef6}
.card{width:100%;max-width:420px;background:rgba(16,26,38,.92);border:1px solid #1e3550;border-radius:20px;
 padding:28px 24px;box-shadow:0 24px 60px rgba(0,0,0,.45)}
.brand{font-size:11px;letter-spacing:.18em;text-transform:uppercase;color:#5fb3ff;font-weight:700;margin-bottom:18px}
.shield{width:52px;height:52px;border-radius:14px;display:flex;align-items:center;justify-content:center;
 background:linear-gradient(135deg,#1d6dd6,#0e3f86);font-size:26px;margin-bottom:16px}
h1{font-size:20px;line-height:1.3;margin:0 0 8px;font-weight:700}
p{margin:0;color:#9fb3c8;font-size:14px;line-height:1.6}
.bar{height:6px;border-radius:99px;background:#12233a;overflow:hidden;margin:22px 0 12px}
.bar span{display:block;height:100%;width:0;background:linear-gradient(90deg,#2f8bff,#6fd3ff);
 border-radius:99px;transition:width .9s linear}
.count{font-size:13px}
.count b{color:#e8eef6}
.msg{margin-top:16px;font-size:13px;color:#7f95ab;min-height:20px}
#ts{margin-top:18px;min-height:0}
.btn{display:inline-block;margin-top:18px;padding:12px 18px;border-radius:12px;background:#1f6fe0;color:#fff;
 text-decoration:none;font-weight:600;font-size:14px;border:0;cursor:pointer}
.btn.ghost{background:transparent;border:1px solid #274666;color:#bcd4ea}
.foot{margin-top:22px;font-size:11px;color:#54697f;line-height:1.6}
`;

function landingPage(env, slug, session, meta) {
  const cfg = config(env);
  const sitekey = (env && env.TURNSTILE_SITEKEY) || "";
  const payload = {
    slug,
    session: session.id,
    wait: cfg.landingWait,
    turnstile: Boolean(sitekey && env.TURNSTILE_SECRET),
    sitekey,
  };
  const js = JSON.stringify(payload).replace(/</g, "\\u003c");
  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Preparing your link…</title><style>${SHELL_CSS}</style></head>
<body><main class="card">
  <div class="brand">AV Link Protection</div>
  <div class="shield">🛡</div>
  <h1>Checking your browser</h1>
  <p>This only takes a few seconds. Keep this page open and you will be taken to the link automatically.</p>
  <div class="bar"><span id="fill"></span></div>
  <p class="count">Verifying · <b id="secs">${cfg.landingWait}</b>s</p>
  <div id="ts"></div>
  <p class="msg" id="msg"></p>
  <noscript><p class="msg">JavaScript is required to continue.</p></noscript>
  <p class="foot">Protected by AV Bypass · your visit is verified once, then you are forwarded.</p>
</main>
<script>
const CONFIG = ${js};
const msg = (t) => { document.getElementById("msg").textContent = t; };
let tsToken = null;
let done = false;

function withTurnstile() {
  if (!CONFIG.turnstile) return;
  if (window.turnstile && window.turnstile.render) {
    window.turnstile.render("#ts", {
      sitekey: CONFIG.sitekey,
      theme: "dark",
      callback: (token) => { tsToken = token; msg(""); }
    });
  } else {
    setTimeout(withTurnstile, 250);
  }
}
withTurnstile();

let left = CONFIG.wait;
const secs = document.getElementById("secs");
const fill = document.getElementById("fill");
const total = Math.max(CONFIG.wait, 1);
const timer = setInterval(() => {
  left -= 1;
  secs.textContent = String(Math.max(left, 0));
  fill.style.width = Math.min(100, ((total - Math.max(left, 0)) / total) * 100) + "%";
  if (left <= 0) { clearInterval(timer); submit(); }
}, 1000);
fill.style.width = "2%";

async function waitForToken(deadline) {
  while (!tsToken && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 250));
  }
  return tsToken;
}

async function submit() {
  if (done) return;
  done = true;
  if (CONFIG.turnstile && !tsToken) {
    msg("Completing verification…");
    await waitForToken(Date.now() + 20000);
  }
  try {
    const res = await fetch("/api/claim", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ slug: CONFIG.slug, session: CONFIG.session, turnstile_token: tsToken })
    });
    const data = await res.json();
    if (data && data.ok && data.finish_url) {
      msg("Verified — opening your link…");
      location.replace(data.finish_url);
      return;
    }
    fail();
  } catch (e) {
    fail();
  }
}

function fail() {
  msg("We could not verify this visit. Press continue to try once more.");
  const box = document.createElement("div");
  const btn = document.createElement("button");
  btn.className = "btn";
  btn.textContent = "Continue";
  const retry = () => { btn.remove(); done = false; submit(); };
  btn.onclick = retry;
  box.appendChild(btn);
  document.querySelector(".card").appendChild(box);
}
</script>
${sitekey && env.TURNSTILE_SECRET ? '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit" async defer></script>' : ""}
</body></html>`;
}

function noticePage(title, body, { retryHref = "", status = 200 } = {}) {
  return page(
    `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>${esc(title)}</title>
<style>${SHELL_CSS}</style></head>
<body><main class="card">
  <div class="brand">AV Link Protection</div>
  <div class="shield">🛡</div>
  <h1>${esc(title)}</h1>
  <p>${esc(body)}</p>
  ${retryHref ? `<a class="btn" href="${esc(retryHref)}">Try again</a>` : ""}
  <p class="foot">If this keeps happening, ask the person who shared the link to send a fresh one.</p>
</main></body></html>`,
    status
  );
}

/**
 * Resolve the PUBLIC landing slug for the "Try again" button.
 *
 * /finish2 only knows the GRANT slug, but landing routes live in links.slug —
 * linking the grant slug made every retry a 404 (cflog 13:53:53). A slug that
 * is already public (/finish denials) is kept as-is. No row -> no button.
 */
async function retrySlug(env, slug) {
  const value = String(slug || "").trim();
  if (!value) return "";
  try {
    const byGrant = await env.DB.prepare(
      "SELECT slug FROM links WHERE grant_slug = ? AND active = 1 ORDER BY created_at DESC LIMIT 1"
    )
      .bind(value)
      .first();
    if (byGrant && byGrant.slug) return String(byGrant.slug);
    const direct = await env.DB.prepare("SELECT slug FROM links WHERE slug = ? AND active = 1")
      .bind(value)
      .first();
    if (direct && direct.slug) return String(direct.slug);
  } catch (error) {
    console.log("retry_slug_failed", error && error.message);
  }
  return "";
}

/** Denial page. 403 by default so the edge log shows the failure (was 200). */
async function retryPage(env, slug, reason, status = 403) {
  const technical = String(reason || "");
  const body = technical.includes("expired") || technical === "replay"
    ? "This link is no longer valid. Ask the person who shared it for a new one."
    : "This step needs a fresh start. Go back to the page that shared the link and open it again.";
  const publicSlug = await retrySlug(env, slug);
  return noticePage("Link needs one more step", body, {
    retryHref: publicSlug ? `/${encodeURIComponent(publicSlug)}` : "",
    status,
  });
}

/* ------------------------------------------------------------------ */
/* Routes: public                                                      */
/* ------------------------------------------------------------------ */

async function landing(request, slug, env) {
  await ensureSchema(env);
  if (!/^[A-Za-z0-9_-]{3,40}$/.test(slug)) {
    return noticePage("Link not found", "This address is not a valid protected link.", { status: 404 });
  }
  const link = await env.DB.prepare("SELECT * FROM links WHERE slug = ? AND active = 1").bind(slug).first();
  if (!link) {
    return noticePage("Link not found", "This link does not exist or has been removed.", { status: 404 });
  }
  if (link.expires_at && Date.now() > link.expires_at) {
    return noticePage("Link expired", "This protected link has expired. Ask the sender for a new one.", { status: 410 });
  }

  const meta = requestMeta(request);
  const cfg = config(env);
  const session = {
    id: randId(24),
    token: randId(32),
    created_at: Date.now(),
    expires_at: Date.now() + cfg.sessionTtlMs,
  };
  const uaHash = await sha256Hex(meta.ua);
  await env.DB.prepare(
    `INSERT INTO sessions (id, slug, token, ua_hash, turnstile_ok, ip, created_at, expires_at)
     VALUES (?, ?, ?, ?, 0, ?, ?, ?)`
  )
    .bind(session.id, slug, session.token, uaHash, meta.ip || null, session.created_at, session.expires_at)
    .run();

  return page(landingPage(env, slug, session, meta), 200, {
    "set-cookie": cookieHeader("lg_s", session.token, Math.floor(cfg.sessionTtlMs / 1000)),
  });
}

async function apiClaim(request, env) {
  await ensureSchema(env);
  if (request.method !== "POST") return json({ ok: false, error: "method_not_allowed" }, 405);
  const body = await safeJson(request);
  const slug = String(body.slug || "").trim();
  const sessionId = String(body.session || "").trim();
  if (!slug || !sessionId) return json({ ok: false, error: "bad_request" }, 400);

  const cfg = config(env);
  const meta = requestMeta(request);
  const session = await env.DB.prepare("SELECT * FROM sessions WHERE id = ? AND slug = ?")
    .bind(sessionId, slug)
    .first();
  if (!session) return json({ ok: false, error: "unknown_session" }, 400);
  if (Date.now() > session.expires_at) return json({ ok: false, error: "session_expired" }, 400);

  const cookie = readCookie(request, "lg_s");
  if (!cookie || !(await timingSafeEqual(cookie, session.token))) {
    await logEvent(env, { slug, kind: "claim_denied", reason: "bad_cookie", meta });
    return json({ ok: false, error: "bad_cookie" }, 403);
  }
  if (!(await timingSafeEqual(await sha256Hex(meta.ua), session.ua_hash))) {
    await logEvent(env, { slug, kind: "claim_denied", reason: "ua_mismatch", meta });
    return json({ ok: false, error: "ua_mismatch" }, 403);
  }
  if (!(await bumpRate(env, `claim:${meta.ip}:${slug}`, 600, 40))) {
    await logEvent(env, { slug, kind: "claim_denied", reason: "rate_limited", meta });
    return json({ ok: false, error: "slow_down" }, 429);
  }

  const link = await env.DB.prepare("SELECT * FROM links WHERE slug = ? AND active = 1").bind(slug).first();
  if (!link) return json({ ok: false, error: "unknown_link" }, 404);
  if (link.expires_at && Date.now() > link.expires_at) return json({ ok: false, error: "link_expired" }, 410);

  if (env.TURNSTILE_SECRET && !env.TURNSTILE_SITEKEY) {
    await logEvent(env, { slug, kind: "claim_denied", reason: "turnstile_misconfigured", meta });
    return json({ ok: false, error: "turnstile_misconfigured" }, 503);
  }
  const captcha = await verifyTurnstile(env, body.turnstile_token, meta.ip);
  if (!captcha.ok) {
    await logEvent(env, { slug, kind: "claim_denied", reason: `captcha:${captcha.reason}`, meta });
    return json({ ok: false, error: "captcha_failed" }, 403);
  }

  await env.DB.prepare("UPDATE sessions SET turnstile_ok = 1 WHERE id = ?").bind(session.id).run();
  const token = randId(32);
  const now = Date.now();
  await env.DB.prepare(
    `INSERT INTO claims (token, session_id, slug, grant_slug, created_at, expires_at)
     VALUES (?, ?, ?, ?, ?, ?)`
  )
    .bind(token, session.id, slug, link.grant_slug, now, now + cfg.tokenTtlMs)
    .run();

  await logEvent(env, { slug, kind: "claim", reason: "issued", meta });
  return json({
    ok: true,
    finish_url: `${baseUrl(env, request)}/finish?t=${token}`,
    expires_in: Math.floor(cfg.tokenTtlMs / 1000),
  });
}

async function finish(request, env, url) {
  await ensureSchema(env);
  const token = String(url.searchParams.get("t") || "").trim();
  const meta = requestMeta(request);
  if (!token) return await retryPage(env, "", "unknown_token");

  const claim = await env.DB.prepare("SELECT * FROM claims WHERE token = ?").bind(token).first();
  if (!claim) return await retryPage(env, "", "unknown_token");
  if (claim.used_at) {
    await logEvent(env, { slug: claim.slug, kind: "finish_denied", reason: "claim_reused", meta });
    return await retryPage(env, claim.slug, "replay");
  }
  if (Date.now() > claim.expires_at) {
    await logEvent(env, { slug: claim.slug, kind: "finish_denied", reason: "claim_expired", meta });
    return await retryPage(env, claim.slug, "expired");
  }

  const now = Date.now();
  const redeem = await env.DB.prepare(
    "UPDATE claims SET used_at = ?, departed_at = ? WHERE token = ? AND used_at IS NULL"
  )
    .bind(now, now, token)
    .run();
  const changed = changesOf(redeem);
  if (!changed) {
    await logEvent(env, { slug: claim.slug, kind: "finish_denied", reason: "claim_race", meta });
    return await retryPage(env, claim.slug, "replay");
  }

  const link = await env.DB.prepare("SELECT * FROM links WHERE slug = ? AND active = 1").bind(claim.slug).first();
  if (!link) return await retryPage(env, claim.slug, "expired");

  await env.DB.prepare("UPDATE grants SET departed_at = ? WHERE slug = ? AND departed_at IS NULL")
    .bind(now, claim.grant_slug)
    .run();

  await logEvent(env, { slug: claim.slug, kind: "finish", reason: "departed", meta });
  return new Response(null, {
    status: 302,
    headers: { location: link.destination, "cache-control": "no-store", "referrer-policy": "no-referrer" },
  });
}

async function finish2(request, env, url) {
  await ensureSchema(env);
  const slug = String(url.searchParams.get("s") || "").trim();
  const token = String(url.searchParams.get("t") || "").trim();
  const meta = requestMeta(request);
  const cfg = config(env);
  const now = Date.now();

  if (!slug || !token) {
    await logEvent(env, { slug: slug || null, kind: "finish2_denied", reason: "missing_params", meta });
    return await retryPage(env, slug, "unknown_grant");
  }

  const grant = await env.DB.prepare("SELECT * FROM grants WHERE slug = ?").bind(slug).first();
  if (!grant) {
    await logEvent(env, { slug, kind: "finish2_denied", reason: "unknown_grant", meta });
    return await retryPage(env, slug, "unknown_grant");
  }

  if (!(await verifyGrantToken(env, grant, token))) {
    await logEvent(env, { slug, kind: "finish2_denied", reason: "token_mismatch", meta, detail: "hard" });
    await strikeGrant(env, slug, true);
    return await retryPage(env, slug, "replay");
  }

  if (grant.used) {
    await logEvent(env, { slug, kind: "finish2_denied", reason: "replay", meta });
    return await retryPage(env, slug, "replay");
  }
  if (now > grant.expires_at) {
    await logEvent(env, { slug, kind: "finish2_denied", reason: "grant_expired", meta });
    return await retryPage(env, slug, "expired");
  }

  let allowed = [];
  try {
    const parsed = JSON.parse(grant.ref_hosts || "[]");
    if (Array.isArray(parsed)) allowed = parsed.map((h) => String(h).toLowerCase());
  } catch {
    allowed = [];
  }

  const dwellMs = typeof grant.departed_at === "number" ? now - grant.departed_at : null;
  const verdict = navProof(request, env, allowed, dwellMs);

  await logEvent(env, {
    slug,
    kind: verdict.pass ? "finish2_ok" : "finish2_denied",
    reason: verdict.reason,
    dwell_ms: dwellMs,
    site: verdict.site,
    mode: verdict.mode,
    dest: verdict.dest,
    ref_host: verdict.refHost,
    meta,
    detail: `policy=${cfg.policy} return_no_referer=${cfg.returnNoReferer ? "allow" : "deny"} dwell_min=${cfg.minDwellMs} deny_count=${grant.deny_count || 0}`,
  });

  if (!verdict.pass) {
    await strikeGrant(env, slug, verdict.hard);
    return await retryPage(env, slug, verdict.hard ? "replay" : "soft");
  }

  // Single-use redemption must be atomic: exactly one attempt wins.
  const redeemed = await env.DB.prepare(
    `UPDATE grants SET used = 1, released_at = ?, released_ip = ?, release_site = ?
     WHERE slug = ? AND used = 0`
  )
    .bind(now, meta.ip || null, verdict.reason, slug)
    .run();

  if (!changesOf(redeemed)) {
    await logEvent(env, { slug, kind: "finish2_denied", reason: "concurrent_replay", meta });
    return await retryPage(env, slug, "replay");
  }

  await env.DB.prepare("UPDATE links SET hits = hits + 1 WHERE grant_slug = ?").bind(slug).run();
  return new Response(null, {
    status: 302,
    headers: {
      location: grant.final_destination,
      "cache-control": "no-store",
      "referrer-policy": "no-referrer",
    },
  });
}

function changesOf(result) {
  if (!result) return 0;
  if (result.meta && typeof result.meta.changes === "number") return result.meta.changes;
  if (typeof result.changes === "number") return result.changes;
  return 0;
}

/* ------------------------------------------------------------------ */
/* Routes: backend (shared secret)                                     */
/* ------------------------------------------------------------------ */

async function requireSecret(request, env) {
  const configured = String((env && env.SHARED_SECRET) || "");
  if (!configured) return false;
  const provided = request.headers.get("x-shared-secret") || "";
  return timingSafeEqual(provided, configured);
}

async function apiGrant(request, env) {
  await ensureSchema(env);
  if (!(await requireSecret(request, env))) return json({ ok: false, error: "unauthorized" }, 401);
  if (request.method !== "POST") return json({ ok: false, error: "method_not_allowed" }, 405);

  const body = await safeJson(request);
  const finalUrl = String(body.final_url || "").trim();
  if (!isHttpUrl(finalUrl)) return json({ ok: false, error: "invalid_final_url" }, 400);

  const cfg = config(env);
  const refHosts = Array.isArray(body.ref_hosts)
    ? [...new Set(body.ref_hosts.map(normalizeHost).filter(Boolean))].slice(0, 10)
    : [];
  const slug = randId(16);
  const now = Date.now();
  const expiresAt = now + cfg.grantTtlMs;
  const token = await mintGrantToken(env, slug, expiresAt);

  await env.DB.prepare(
    `INSERT INTO grants (slug, final_destination, token, session_id, ref_hosts, created_at, expires_at, used, deny_count)
     VALUES (?, ?, ?, NULL, ?, ?, ?, 0, 0)`
  )
    .bind(slug, finalUrl, token, JSON.stringify(refHosts), now, expiresAt)
    .run();

  for (const host of refHosts) {
    await env.DB.prepare("INSERT OR IGNORE INTO ref_hosts (grant_slug, host) VALUES (?, ?)")
      .bind(slug, host)
      .run();
  }

  await logEvent(env, {
    slug,
    kind: "grant",
    reason: "minted",
    meta: requestMeta(request),
    detail: `ref_hosts=${refHosts.join(",")} ttl_min=${Math.floor(cfg.grantTtlMs / 60000)}`,
  });

  return json({
    ok: true,
    grant_slug: slug,
    finish2_url: `${baseUrl(env, request)}/finish2?s=${slug}&t=${token}`,
    expires_at: expiresAt,
  });
}

async function apiProtect(request, env) {
  await ensureSchema(env);
  if (!(await requireSecret(request, env))) return json({ ok: false, error: "unauthorized" }, 401);
  if (request.method !== "POST") return json({ ok: false, error: "method_not_allowed" }, 405);

  const body = await safeJson(request);
  const destination = String(body.destination || "").trim();
  const grantSlug = String(body.grant_slug || "").trim();
  if (!isHttpUrl(destination)) return json({ ok: false, error: "invalid_destination" }, 400);
  if (!grantSlug) return json({ ok: false, error: "missing_grant" }, 400);

  const grant = await env.DB.prepare("SELECT slug, expires_at, used FROM grants WHERE slug = ?")
    .bind(grantSlug)
    .first();
  if (!grant) return json({ ok: false, error: "unknown_grant" }, 404);
  if (Date.now() > grant.expires_at) return json({ ok: false, error: "grant_expired" }, 410);

  let slug = "";
  for (let attempt = 0; attempt < 4; attempt += 1) {
    const candidate = randId(8);
    try {
      await env.DB.prepare(
        `INSERT INTO links (slug, destination, grant_slug, created_at, expires_at, hits, active)
         VALUES (?, ?, ?, ?, ?, 0, 1)`
      )
        .bind(candidate, destination, grantSlug, Date.now(), grant.expires_at)
        .run();
      slug = candidate;
      break;
    } catch (error) {
      if (attempt === 3) throw error;
    }
  }

  await logEvent(env, {
    slug,
    kind: "protect",
    reason: "wrapped",
    meta: requestMeta(request),
    detail: `grant=${grantSlug}`,
  });

  return json({ ok: true, slug, public_url: `${baseUrl(env, request)}/${slug}` });
}

async function apiStatus(request, env) {
  await ensureSchema(env);
  if (!(await requireSecret(request, env))) return json({ ok: false, error: "unauthorized" }, 401);
  if (request.method !== "POST") return json({ ok: false, error: "method_not_allowed" }, 405);

  const cfg = config(env);
  const now = Date.now();
  const active = await env.DB.prepare("SELECT COUNT(*) AS n FROM links WHERE active = 1").bind().first();
  const pending = await env.DB.prepare("SELECT COUNT(*) AS n FROM grants WHERE used = 0 AND expires_at > ?")
    .bind(now)
    .first();

  return json({
    ok: true,
    service: "avbypass-worker",
    version: VERSION,
    return_policy: cfg.policy,
    min_dwell_seconds: Math.floor(cfg.minDwellMs / 1000),
    return_no_referer: cfg.returnNoReferer ? "allow" : "deny",
    allow_empty_referer: cfg.allowEmptyReferer,
    turnstile: cfg.turnstileOn,
    turnstile_misconfigured: Boolean((env.TURNSTILE_SECRET && !env.TURNSTILE_SITEKEY) || (!env.TURNSTILE_SECRET && env.TURNSTILE_SITEKEY)),
    landing_wait_seconds: cfg.landingWait,
    token_ttl_seconds: Math.floor(cfg.tokenTtlMs / 1000),
    grant_ttl_minutes: Math.floor(cfg.grantTtlMs / 60000),
    active_links: active ? active.n : 0,
    pending_grants: pending ? pending.n : 0,
    server_time: new Date(now).toISOString(),
  });
}

async function apiHealth(request, env) {
  try {
    await ensureSchema(env);
    const row = await env.DB.prepare("SELECT 1 AS ok").bind().first();
    if (!row || row.ok !== 1) throw new Error("db_probe_failed");
    return json({ ok: true, service: "avbypass-worker", version: VERSION, db: "ok" });
  } catch (error) {
    return json({ ok: false, service: "avbypass-worker", version: VERSION, db: "error" }, 503);
  }
}

/* ------------------------------------------------------------------ */
/* Router                                                              */
/* ------------------------------------------------------------------ */

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;
    try {
      if (path === "/api/health") return await apiHealth(request, env);
      if (path === "/api/grant") return await apiGrant(request, env);
      if (path === "/api/protect") return await apiProtect(request, env);
      if (path === "/api/status") return await apiStatus(request, env);
      if (path === "/api/claim") return await apiClaim(request, env);
      if (path === "/favicon.ico") {
        return new Response(null, { status: 204, headers: { "cache-control": "public, max-age=86400" } });
      }
      if (path === "/finish") return await finish(request, env, url);
      if (path === "/finish2") return await finish2(request, env, url);
      if (path === "/" || path === "") {
        return noticePage("AV Bypass protection", "This host serves protected links only. Open the link you were given.", {
          status: 200,
        });
      }
      if (path.startsWith("/api/")) return json({ ok: false, error: "not_found" }, 404);
      const slug = path.slice(1);
      if (slug.includes("/")) return noticePage("Link not found", "This address is not a protected link.", { status: 404 });
      return await landing(request, slug, env);
    } catch (error) {
      console.log("worker_error", path, error && (error.stack || error.message));
      if (path.startsWith("/api/")) return json({ ok: false, error: "internal_error" }, 500);
      return noticePage("Something went wrong", "This page could not be loaded. Reload in a moment.", { status: 500 });
    }
  },
};

export { navProof, VERSION, config };
