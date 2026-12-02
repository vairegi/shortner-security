# AV Bypass Bot — Link Protection as a Service

A standalone Telegram bot + FastAPI service that turns a user's own URL shortener into
a **protected** shortener: every link is created through a Cloudflare Worker gate that
refuses bypass bots, then handed back as one public `https://<worker-host>/<slug>` URL.

* Bot UX: Telegram, webhook mode, python-telegram-bot 21.11.1
* API: FastAPI + uvicorn on Render
* Data: MongoDB Atlas (motor, async only)
* Gate: a separate Cloudflare Worker + D1 database of its own

Nothing here shares a database, token, Worker or Cloudflare account with any other
project.

**v2 (2026-12-01) adds, on top of v1:**

1. **Uptime**: a cheap `/health` (GET + HEAD, JSON incl. `db`/`bot`/`uptime_s`), a
   boot self-test log line, and the UptimeRobot recipe in §4.5.
2. **AD-FILE-SHARE compatibility**: `GET /api/shorten/compat` plus the
   `GET /api/shorten` alias in the family format; `POST /api/shorten` unchanged (§6).
3. **Universal shortener detection**: the `generic` fallback adapter + `probe()` so an
   unknown domain is verified automatically instead of rejected (§7).
4. **Log-proven bug fixes**: non-fatal Telegram startup with 60 s retries, a forgiving
   `SECRET_KEY`, HEAD handlers (no more 405), and a safe `editMessageText` helper
   (not-modified ignored, over-long text falls back to a fresh message) — §13.

**v3 (2026-12-02) fixes the “Link needs one more step” dead end and adds Remove Site:**

1. **Referer-less returns pass by default.** Shortener providers strip the `Referer` on
   the return redirect, so `RETURN_NO_REFERER` now defaults to **allow**; `deny` stays
   available as the strictest opt-out (§8.1). **The Worker must be redeployed.**
2. **The retry button works.** It now resolves the public landing slug from the grant —
   it used to link the grant slug and 404 on every tap.
3. **Denials answer 403** (was 200), so the Cloudflare log shows a failure instead of a
   success; `/favicon.ico` answers 204 instead of 404.
4. **Remove Site** in the bot: 🗑️ on the Developer API screen, a confirm screen that
   names the key, and a delete scoped to `(user_id, our_api_key)` — the key 401s
   immediately (§9.1).

---

## 1. How a link is made

```
client ──POST /api/shorten {url} + X-API-Key──▶ FastAPI
                                                │ 1. shortener row by our_api_key (constant-time compare)
                                                │ 2. validate http(s) url
                                                │ 3. POST worker /api/grant {final_url, ref_hosts}
                                                │       ◀── {grant_slug, finish2_url}
                                                │ 4. provider.shorten(domain, key, finish2_url)
                                                │       ◀── short_link (e.g. https://short.test/abc)
                                                │ 5. POST worker /api/protect {destination: short_link, grant_slug}
                                                │       ◀── {public_url}
                                                ▼
client ◀── {shortened_url: public_url, status: success}
```

A visitor then walks the gate:

```
GET /<slug>   landing (Turnstile + wait + lg_s cookie, UA-bound)
POST /api/claim  → single-use /finish token (90 s)
GET /finish?t=   → 302 to the provider's short link (records the departure time)
   … provider page …
GET /finish2?s=&t= → return binding → 302 to the real destination
```

If the Worker is unreachable the API **never** hands out an unprotected link: the call
is logged as `failed` and returns a 502-shaped error.

Two client shapes run that same pipeline (same grant → provider → protect → log →
counters):

* `POST /api/shorten` — the native JSON API (`X-API-Key` header).
* `GET /api/shorten/compat` (and its alias `GET /api/shorten`) — the "shortener
  script" family format (`?api=…&url=…&format=json|text`) that AD-FILE-SHARE
  speaks. See §6.

---

## 2. Repository layout

```
avbypass-bot/
├── main.py               FastAPI app, /webhook, /health, /api/shorten pipeline
├── bot.py                PTB application (webhook mode) + handler wiring
├── handlers.py           commands, menus, screens, the add-shortener conversation
├── db.py                 motor client, indexes, users/shorteners/call_logs/settings
├── shortener/            adapter package (spec §11 “shortener.py”)
│   ├── __init__.py       registry, detection, shorten() entry point
│   ├── base.py           BaseShortener + ShortenerError
│   ├── family.py         shared “shortener script” GET /api adapter
│   ├── adapters/         arolinks, mdiskshort, gplinks, atlinks, shortest, liteshort,
│   │                     generic (fallback, probe-verified only)
├── worker_client.py      Worker HTTP client (grant / protect / status / health)
├── admin.py              owner-only commands and confirmations
├── utils.py              env, escaping, keys, Fernet, URL checks, HTTP factory
├── ui.py                 every screen: copy, boxes, keyboards, empty states
├── worker/
│   ├── worker.js         Cloudflare Worker (D1, Turnstile, return binding)
│   ├── schema.sql        D1 schema (also applied by the Worker itself)
│   └── test_worker.mjs   real worker.js against node:sqlite (84 assertions)
├── tests/test_all.py     43 end-to-end tests (FastAPI + PTB + adapters, mocked I/O)
├── tests/test_fixes.py   28 tests for v2: compat API, generic probe, health, startup
├── tests/test_remove_site.py  15 tests for v3: Remove Site UI, delete scope, key 401
├── requirements.txt
├── runtime.txt           python-3.11.9 (Render ignores it — see §4.3)
├── .python-version       3.11.9 (read by Render's native Python buildpack)
└── GUIDE.md              this file
```

---

## 3. Local run

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export BOT_TOKEN=...            # from @BotFather
export SECRET_KEY=...           # see §5
export MONGO_URI=mongodb://127.0.0.1:27017
export MONGO_DB_NAME=avbypass_bot
export CF_WORKER_URL=https://avbypass-worker.<you>.workers.dev
export CF_WORKER_SECRET=...
export OWNER_ID=123456789
export OUR_WEB_URL=https://<your-public-url>
export WEBHOOK_SECRET=...
uvicorn main:app --host 0.0.0.0 --port 8000
```

For local development without a public URL, leave `OUR_WEB_URL`/`WEBHOOK_SECRET` empty:
the app starts, registers no webhook, and you drive the API directly. (The bot itself
only receives updates through the webhook, so to test the bot locally expose the port
with a tunnel and set both variables.)

---

## 4. Deploy

### 4.1 MongoDB Atlas

1. Create a free M0 cluster, then a database user with `readWrite` on one database.
2. Network access: allow Render's egress IPs, or `0.0.0.0/0` while testing.
3. Copy the SRV string into `MONGO_URI`, and set `MONGO_DB_NAME=avbypass_bot`.
   Indexes are created automatically on startup (`db.ensure_indexes()`), including the
   two unique ones: `our_api_key` and `(user_id, shortener_domain)`.

### 4.2 Cloudflare Worker + D1 + Turnstile

Use a **separate Cloudflare account** for this project.

```bash
npm i -D wrangler            # once
npx wrangler login
npx wrangler d1 create avbypass            # copy the database_id into wrangler.toml
npx wrangler d1 execute avbypass --remote --file worker/schema.sql   # optional; the Worker also self-migrates
```

`wrangler.toml` next to `worker/worker.js`:

```toml
name = "avbypass-worker"
main = "worker/worker.js"
compatibility_date = "2026-01-01"

[[d1_databases]]
binding = "DB"
database_name = "avbypass"
database_id = "<from wrangler d1 create>"
```

Secrets and vars:

```bash
npx wrangler secret put SHARED_SECRET     # openssl rand -hex 32
npx wrangler secret put HMAC_SECRET       # openssl rand -hex 32
npx wrangler secret put TURNSTILE_SECRET  # Cloudflare dashboard → Turnstile → your widget
npx wrangler secret put TURNSTILE_SITEKEY # the widget's site key (public, but keep it together)
npx wrangler deploy
```

Plain vars (`[vars]` in wrangler.toml or the dashboard):

```toml
[vars]
WORKER_HOSTNAME     = "avbypass-worker.<you>.workers.dev"
MIN_DWELL_SECONDS   = "8"
RETURN_POLICY       = "nav_only"
RETURN_NO_REFERER   = "allow"   # allow | deny (default when unset: allow)
ALLOW_EMPTY_REFERER = "false"
GRANT_TTL_MINUTES   = "60"
LANDING_WAIT_SECONDS= "15"
TOKEN_TTL_SECONDS   = "90"
```

Turnstile: Cloudflare dashboard → Turnstile → Add widget → domain = your Worker host
(and any custom domain). Invisible or managed mode both work; the landing page renders
the widget explicitly and waits for its token.

`CF_WORKER_URL` on Render must be the Worker host **with** `https://` and **without** a
trailing slash. `CF_WORKER_SECRET` must equal the Worker's `SHARED_SECRET`.

### 4.3 Render

* New → Web Service → this repo.
* Build: `pip install -r requirements.txt`
* Start: `uvicorn main:app --host 0.0.0.0 --port $PORT`
* Health check path: `/health`
* Add every variable from §5.1.

**Pin Python 3.11 explicitly.** The 2026-12-01 deploy log shows Render building with
`/opt/render/project/python/Python-3.14.10` even though `runtime.txt` said
`python-3.11.9` — Render's native runtime ignores `runtime.txt` for this service. Set
the environment variable `PYTHON_VERSION=3.11.9` in the Render dashboard (the
`.python-version` file in the repo says the same thing), then redeploy and confirm the
build log prints 3.11.9 before trusting the deploy. PTB 21.11.1 and this code are
tested on 3.11/3.12 only.

The service still **starts and serves HTTP if Telegram is unreachable**: bot startup is
retried with backoff and, if it never answers, a background task keeps retrying every
60 s while `/health` reports `"bot": "error"`. See §13.

### 4.4 Webhook

The app registers the webhook itself at startup when `OUR_WEB_URL` and `WEBHOOK_SECRET`
are set:

```
https://<OUR_WEB_URL>/webhook   secret_token = WEBHOOK_SECRET
```

Verify from a shell:

```bash
curl "https://api.telegram.org/bot$BOT_TOKEN/getWebhookInfo"
```

`/webhook` rejects a missing or wrong `X-Telegram-Bot-Api-Secret-Token` with 403 and
returns `{"ok": true}` immediately; the update is processed in a background task.

### 4.5 Keep it awake (Render free tier)

Render's free web service spins down after ~15 minutes without traffic; the next
request has to cold-start it. LinkProtect's own log proves the gap: at **13:07:44**
the process was shut down and at **13:13:43** it was started again — about six minutes
of downtime. That is the platform, not the code: no in-app timer can wake a sleeping
instance, and a self-ping loop inside the app would only burn free hours while asleep
(the process is not running to send it).

What stops the spin-down is one external HTTP monitor:

1. Create the monitor **immediately after the first successful deploy**.
2. Type: **HTTP(s)**.
3. URL: `https://<your-service>.onrender.com/health`.
4. Interval: **5 minutes** (this is the setting that matters — shorter than Render's
   15-minute idle window).
5. Timeout: **30 seconds** (a cold start can take most of that).
6. Expected status: **200**.
7. Turn on the **down alert** for that monitor so you hear about a real outage.

The same `/health` URL is the deploy health check, so a deploy that cannot reach Mongo
fails visibly there instead of silently.

`/health` is deliberately cheap: one Mongo `ping` (a real round trip, no aggregation)
plus a few in-memory counters. `HEAD /health` answers the same status and headers with
no body, so platform probes that use HEAD no longer get a 405.

Do **not** add a self-ping loop inside the service: it cannot wake its own sleeping
instance, wastes free instance hours, and hides real outages from the monitor.

---

## 5. Environment variables

### 5.1 Bot service (Render)

| Name | Required | Example | What it is |
|---|---|---|---|
| `BOT_TOKEN` | yes | `7123456:AAH…` | @BotFather token |
| `WEBHOOK_SECRET` | yes¹ | `…` | Telegram's `secret_token` for `/webhook` |
| `MONGO_URI` | yes | `mongodb+srv://…` | Atlas connection string |
| `MONGO_DB_NAME` | no | `avbypass_bot` | database name |
| `CF_WORKER_URL` | yes | `https://avbypass-worker.x.workers.dev` | Worker base URL |
| `CF_WORKER_SECRET` | yes | `…` | must equal the Worker's `SHARED_SECRET` |
| `OWNER_ID` | yes | `123456789` | Telegram user id allowed to run `/admin` … |
| `OUR_WEB_URL` | yes¹ | `https://avbypass.onrender.com` | public URL of this service |
| `API_KEY_PREFIX` | no | `av_botz_` | prefix for customer keys |
| `SECRET_KEY` | yes | `…` | encrypts shortener API keys at rest — a real Fernet key **or** any passphrase (derived deterministically, see below) |
| `REQUEST_TIMEOUT_SECONDS` | no | `15` | outbound HTTP timeout |
| `PYTHON_VERSION` | no | `3.11.9` | pins the runtime — Render ignored `runtime.txt` and ran 3.14 (see §4.3) |

¹ Required in production. Without them the service still runs (useful for API-only
testing) but no webhook is registered.

**`SECRET_KEY` accepts a passphrase.** The v1 service crashed every add-flow when
`SECRET_KEY` was a normal passphrase ("Fernet key must be 32 url-safe base64-encoded
bytes"). v2 behaves like this:

* A valid Fernet key is used **unchanged** (and rows written with it keep working).
* Anything else is derived deterministically:
  `urlsafe_b64encode(sha256(secret.encode()).digest())`. One warning line is logged at
  startup — `SECRET_KEY is a passphrase; derived a Fernet key` — and the secret itself
  is never logged.
* Decryption tries the raw key (when it parses) **and then** the derived key, so a row
  written by either deploy is readable.
* An empty `SECRET_KEY` is still an error for encryption: nothing is encrypted with a
  key everybody knows.

Generate:

```bash
# Fernet key for SECRET_KEY — changing it makes stored shortener keys unreadable
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# webhook secret
python -c "import secrets; print(secrets.token_urlsafe(48))"

# Worker shared secret (use the same value as the Worker's SHARED_SECRET / HMAC_SECRET)
openssl rand -hex 32

# your Telegram id
# message @userinfobot, or read it from a getUpdates dump
```

### 5.2 Worker (Cloudflare)

| Name | Required | Default | Meaning |
|---|---|---|---|
| `DB` | yes | — | D1 binding (see wrangler.toml) |
| `WORKER_HOSTNAME` | yes | request host | host used to build `finish2_url` / `public_url` |
| `SHARED_SECRET` | yes | — | `x-shared-secret` for `/api/grant`, `/api/protect`, `/api/status` |
| `HMAC_SECRET` | yes | — | signs grant tokens (`nonce.expiry.signature`) |
| `TURNSTILE_SITEKEY` | yes | — | Turnstile widget site key |
| `TURNSTILE_SECRET` | yes | — | Turnstile secret; **set both or neither** (see §12) |
| `MIN_DWELL_SECONDS` | no | `8` | minimum dwell between `/finish` and `/finish2` |
| `RETURN_POLICY` | no | `nav_only` | `legacy` \| `nav_only` \| `strict` |
| `RETURN_NO_REFERER` | no | `allow` | `allow`/`true`/`1` lets a referer-less navigation pass; `deny`/`false`/`0` refuses it (nav_only). Unset = **allow** — providers strip the Referer (§8.1) |
| `ALLOW_EMPTY_REFERER` | no | `false` | legacy-only compatibility; never a pass on its own |
| `GRANT_TTL_MINUTES` | no | `60` | lifetime of a grant |
| `LANDING_WAIT_SECONDS` | no | `15` | countdown on the landing page |
| `TOKEN_TTL_SECONDS` | no | `90` | lifetime of the single-use `/finish` token |

The bot's 🛡️ Security screen reads these live from `POST /api/status`.

### 5.3 Required Cloudflare-side pairs

| Render | Cloudflare |
|---|---|
| `CF_WORKER_URL` | the deployed Worker host |
| `CF_WORKER_SECRET` | `SHARED_SECRET` |
| `OUR_WEB_URL` | — (webhook only) |

---

## 6. HTTP API

### `POST /api/shorten`

```bash
curl -X POST https://<OUR_WEB_URL>/api/shorten \
  -H "X-API-Key: av_botz_xxxxxxxxxxxxxxxxxxxxxxxx" \
  -H "Content-Type: application/json" \
  -d '{"url":"https://example.com/page"}'
```

Success `200`:

```json
{"shortened_url": "https://avbypass-worker.x.workers.dev/Ab12Cd34", "status": "success"}
```

Failures:

| Status | `code` | When |
|---|---|---|
| 401 | `missing_key` / `invalid_key` | no header, unknown key, or a key that differs by one character |
| 400 | `invalid_url` / `invalid_body` | not absolute http(s), empty, or a malformed body |
| 502 | `provider_error` | the shortener rejected the key, timed out or returned garbage |
| 502 | `worker_unavailable` | the protection layer is unreachable — **no link is ever returned** |
| 502 | `credential_error` | the stored key cannot be decrypted (e.g. `SECRET_KEY` was rotated) |

Every attempt that reaches the pipeline — success or failure — creates a `call_logs`
row and increments `total_calls` (`successful_calls` only on success).

### `GET /api/shorten/compat`

The family-format API for "shortener script" clients such as **AD-FILE-SHARE**.
`GET /api/shorten` with the same query parameters is an **alias**, so a client whose
stored base URL is `https://<service>/api/shorten` works without being reconfigured.
`POST /api/shorten` is unchanged.

```bash
# JSON (default)
curl "https://<OUR_WEB_URL>/api/shorten/compat?api=av_botz_xxxxxxxx&url=https%3A%2F%2Fexample.com%2Fpage&format=json"

# Text (what AD-FILE-SHARE sends): the bare protected URL, text/plain
curl "https://<OUR_WEB_URL>/api/shorten/compat?api=av_botz_xxxxxxxx&url=https%3A%2F%2Fexample.com%2Fpage&format=text"

# Same call through the alias a family client may already have saved
curl "https://<OUR_WEB_URL>/api/shorten?api=av_botz_xxxxxxxx&url=https%3A%2F%2Fexample.com%2Fpage&format=text"
```

| Case | `format=json` (default) | `format=text` |
|---|---|---|
| success | `200 {"status":"success","shortenedUrl":"https://…"}` | `200`, bare URL as `text/plain` |
| bad/unknown `api` | `200 {"status":"error","message":"Invalid API key"}` | `200`, **empty** body |
| bad `url` | `200 {"status":"error","message":"Invalid url — …"}` | `200`, empty body |
| provider down | `200 {"status":"error","message":"<provider reason>"}` | `200`, empty body |
| worker down | `200 {"status":"error","message":"Protection layer is unavailable…"}` | `200`, empty body |

Application-level failures are **HTTP 200** on purpose: that is what the family
contract does, and AD-FILE-SHARE treats a non-2xx as a hard failure. Only a genuinely
unhandled error returns `500`. Any `format` other than `text` gets JSON.

Auth is the `api` query parameter compared against the site's key with
`hmac.compare_digest`. A missing or unknown key is answered in the family shape and
logged nowhere (there is no site to attribute it to). Every call that reaches the
pipeline writes a `call_logs` row and bumps the counters, exactly like POST.

**AD-FILE-SHARE setup** (`/shortenerapi add`), where `<name>` is any label:

```
/shortenerapi add <name> https://<your-service>.onrender.com/api/shorten/compat av_botz_XXXX
```

The bot's **Developer API** screen shows this GET URL as the primary `WEB URL` and the
POST endpoint with its headers/body as the alternative.

### `GET /health`

```json
{"service": "avbypass-bot", "status": "ok", "version": "2.0.0", "uptime_s": 1234,
 "db": "ok", "bot": "ok", "time": "2026-12-01T14:00:00+00:00",
 "database": "connected", "worker_configured": true}
```

* `200` when the Mongo ping succeeds; `503` with `"status": "error"`, `"db": "error"` and
  `"database": "unreachable"` when it does not.
* `bot` is `"ok"` (started + webhook registered), `"starting"` (lifespan not finished)
  or `"error"` (Telegram unreachable — a background task is retrying every 60 s).
* `database` / `worker_configured` are kept from v1 so existing dashboards keep working.
* `GET` and `HEAD` both answer; HEAD returns the same status and content type with no
  body. The first successful evaluation logs `health self-test ok` once.

### `POST /webhook`

Telegram only. Requires `X-Telegram-Bot-Api-Secret-Token == WEBHOOK_SECRET`; always
answers immediately and processes in the background.

---

## 7. Provider adapters

Every adapter implements the same interface:

```python
await provider.shorten(domain, api_key, url) -> "https://<domain>/abc123"
# raises ShortenerError(message, kind) — message is safe to show a user
```

`length`-checked: success JSON *and* text bodies, provider error payloads, non-200,
timeouts and unparsable bodies are all handled; nothing is stubbed.

| Provider | Adapter id | Auto-detect hosts | Endpoint | Parameters | Success shape | Error shape |
|---|---|---|---|---|---|---|
| Arolinks | `arolinks` | `arolinks.com` | `GET /api` | `api`, `url`, `format=json` | `{"status":"success","shortenedUrl":…}` | `{"status":"error","message":…}` |
| Mdiskshort | `mdiskshort` | `mdiskshort.in`, `mdiskshort.com` | `GET /api` | same | same | same |
| GPLinks | `gplinks` | `gplinks.com`, `gplinks.in` | `GET /api` | same | same | same |
| ATLinks | `atlinks` | `atglinks.com` | `GET /api` | same | same | same |
| Shortest | `shortest` | `shortest.io` | `GET /api` | same | family-standard **(assumed)** | family-standard **(assumed)** |
| Liteshort | `liteshort` | manual only | `POST /` | form `long`, optional `short`, HTTP Basic auth | `{"success":true,"result":…}` | `{"success":false,"message":…}` |
| **Generic (Family API)** | `generic` | none — **probe only** | `GET /api` | `api`, `url`, `format=json` | `{"status":"success","shortenedUrl":…}` | `{"status":"error","message":…}` |

Observed on 2026-12-01 (live, no invented endpoints):

* `GET https://{gplinks.com, gplinks.in, arolinks.com, mdiskshort.in, atglinks.com}/api?api=TESTKEY&url=…&format=json`
  → `200` `{"status":"error","message":"Invalid API token","shortenedUrl":""}` — same body, same script.
* `…&format=text` on `atglinks.com` → `200` empty body on error (the family's text mode prints only the link).
* `shortest.io` is a **parked domain for sale** and serves no API docs; its `/api` route still
  answers but redirects to `/lander`. The adapter follows the family contract and is listed
  under limitations.
* `atlinks.in` does not resolve, `atlinks.com` is a parked 404 → only `atglinks.com` is claimed.
* Liteshort is the self-hosted open-source project (`132ikl/liteshort` v1.3.0): `POST /` with
  form field `long`, JSON only when `Accept: application/json`, Basic auth from
  `admin_username`/`admin_password`. Its API key is therefore `user:password` (a bare key is
  sent with the username `admin`).

### The generic fallback (any family host)

Almost every hosted shortener runs the same script, so an unknown domain is no longer
rejected. When a user sends a domain that matches **no** named adapter:

1. The bot asks for the API key (no provider menu).
2. It runs `probe(domain, api_key, test_url)` — `GET https://<domain>/api?api=…&url=…&format=json`
   with the normal outbound timeout — and classifies the answer:

| Probe result | Meaning | What the user sees |
|---|---|---|
| `SUCCESS` | `{"status":"success","shortenedUrl":"…"}` | the site is saved with `provider_id="generic"`, label **Generic (Family API)**, then the normal success screen |
| `FAMILY_ERROR` | JSON with `status: error/failed` + a `message` — it **is** a family API, the key or params are wrong | “❌ Could not verify this domain.” + the provider's own message + `🔁 Try again` / `🧩 Choose provider` / `✖ Cancel`; nothing is saved |
| `NOT_FAMILY` | non-JSON, HTML, empty body, 404, Cloudflare challenge, or a JSON shape without the family fields | “❌ Could not verify this domain. Make sure it uses the standard shortener API format.” + the same buttons |
| `UNREACHABLE` | timeout, DNS failure, TLS error | same as NOT_FAMILY |

`🧩 Choose provider` opens the existing picker as a deliberate override (Liteshort is
still manual-only there). Detection order is unchanged: every named adapter is checked
first, and the generic adapter is registered **last** in `shortener/__init__.py` with
`fallback = True`, so it never appears in the picker and never shadows a named host.
A saved generic site shortens exactly like any family adapter and shows its label in
Sites, Statistics, History, Logs and the Developer API screen.

### Add or replace a provider

1. Create `shortener/adapters/<name>.py`:

```python
from ..family import FamilyShortener

class NewShortener(FamilyShortener):
    name = "newshort"          # stable id stored in Mongo (provider_id)
    label = "NewShort"         # what the UI shows
    hosts = ("newshort.com",)  # aliases for auto-detection
    endpoint_path = "/api"
    api_param = "api"
    url_param = "url"
    format_param = "format"
    format_value = "json"
```

For a different protocol subclass `BaseShortener` and implement `shorten()` plus
`parse_response()`; raise `ShortenerError` with a user-facing sentence for every failure
mode (invalid key, timeout, non-200, unparsable body). Never invent an endpoint you have
not verified — if the docs are missing, use the family shape and set
`assumed = "…"` in the class; it then appears under Limitations here and in
`shortener.assumed_notes()`.

2. Register it in `shortener/adapters/__init__.py` and in `_ADAPTERS` in
   `shortener/__init__.py` (order = the picker order).
3. Remove an adapter by deleting it from those two lists — existing sites keep their
   `provider_id` and start returning `unsupported` instead of failing silently.
4. Add tests in `tests/test_all.py` under “Provider adapters”: success, error payload,
   non-200, timeout, garbage body.

---

## 8. Security model (Worker)

Return binding is an **ordered** table; the first matching rule decides:

| # | Signal | Verdict |
|---|---|---|
| 0 | no Referer and no `Sec-Fetch-*` at all | **hard deny** + burn (webview/app click) |
| 1 | Referer that is not `https://` (`android-app://`, `tg://`, `intent://`, `http://`) | **hard deny** + burn |
| 2 | `Sec-Fetch-Site: none` | **hard deny** + burn (address-bar paste) |
| 3 | `Sec-Fetch-Mode` ≠ `navigate` or `Sec-Fetch-Dest` ≠ `document` | **hard deny** + burn |
| 4 | dwell < `MIN_DWELL_SECONDS` (clock measured from our own `/finish` record) | **hard deny** + burn |
| 5 | https Referer whose host is in `ref_hosts` | **pass** |
| 6 | https Referer with an unknown host | soft deny (logged for observation) |
| 7 | no Referer, `cross-site`/`same-site` + navigate/document + dwell | **pass** (default); `RETURN_NO_REFERER=deny` turns this into a soft deny (nav_only) |
| 8 | no Referer under `strict` | soft deny |
| 9 | no Referer under `legacy` | pass; `ALLOW_EMPTY_REFERER` widens accepted `Sec-Fetch-Site` values but never allows a header-less request |

* A **hard** denial burns the grant immediately (`used = 1`).
* Two **soft** denials burn it.
* Release is a single atomic `UPDATE … WHERE used = 0`; concurrent redemption produces
  exactly one 302 and everyone else gets the friendly retry page.
* A grant token is `nonce.expiry.HMAC-SHA256(nonce, slug, expiry)`; the exact token is
  also stored on the row, so a tampered token fails both checks.
* Every attempt is logged with reason, dwell, `Sec-Fetch-*`, referer host, UA, IP and
  `cf.country`/`cf.asn`. Denial pages never accuse and never reveal the destination.
* Claims are rate-limited per IP+slug (40 / 10 min).

### 8.1 Referer-less returns — why the default is now `allow`

The 2026-12-02 Cloudflare log shows the whole failure:

```
13:49:58  GET /finish?t=…      302  (departure recorded)
13:53:44  GET /finish2?s=…&t=…  200  sec-fetch-site: cross-site, sec-fetch-mode:
                                    navigate, sec-fetch-dest: document, NO referer,
                                    dwell 3m46s  ->  "Link needs one more step"
```

The visitor did everything right. The provider (arolinks.com) strips the `Referer` when
it redirects back to `/finish2`, so the request arrives with no referer at all. Rule 7 is
the only rule that can accept that shape, and in v1/v2 it required
`RETURN_NO_REFERER=allow` while the code defaulted to `false` — so **every** legitimate
return was refused, at the last step, after the user had already solved the CAPTCHA and
the shortener.

v3 changes the default to **allow** and makes the variable a plain switch:

| `RETURN_NO_REFERER` | Referer-less `cross-site`/`same-site` + navigate/document + dwell |
|---|---|
| unset (default) | pass, `reason=refererless_allowed` |
| `allow` / `true` / `1` / `yes` | pass |
| `deny` / `false` / `0` / `no` | soft deny, `reason=refererless_not_allowed` |

Every other guard is unchanged: header-less requests are still a hard deny, app-scheme or
non-https referers burn the grant, `Sec-Fetch-Site: none` is an address-bar paste, a
non-navigation is scripted, the dwell floor still applies, a known referer still passes,
and redemption is still single-use and atomic.

**The trade-off, stated plainly:** a referer-less navigation that waited the dwell floor
is indistinguishable from a real provider return — and also from an app/webview click
that a bypass tool drives through a real browser. `RETURN_NO_REFERER=deny` restores the
old refusal for operators who prefer that, at the cost of breaking every real visitor on
a provider that strips the Referer. `RETURN_POLICY=strict` also refuses these.

**Deploy note:** this is a Worker change. Nothing in the bot affects it. Run
`npx wrangler deploy` (or paste the new `worker/worker.js` in the dashboard) and confirm
with `POST /api/status` → `"return_no_referer": "allow"`. The per-attempt `detail` in the
D1 `logs` row now also records `return_no_referer=allow|deny`, so the deployed setting is
visible next to every attempt.

**The retry link.** `/finish2` denials used to build “Try again” from the **grant** slug
(`s=`). Landing routes live in `links.slug`, so the button 404'd (log 13:53:53:
`GET /MXCfwonK9ENurIzo -> 404`). `retryPage()` now resolves the public slug with
`SELECT slug FROM links WHERE grant_slug = ?` and, when there is no row, renders the page
without a button. Denials answer **403** so they are visible as failures in the
Cloudflare log; “Link not found” stays 404, “Link expired” stays 410, the bare host page
stays 200.

---

## 9. Operations

**Logs.** Render log stream shows `INFO`/`WARNING` lines per call; the bot's 📋 Logs
screen is the user-facing view. Worker logs live in Cloudflare → Workers → Logs; every
detail is also in the D1 `logs` table:

```sql
SELECT ts, slug, kind, reason, dwell_ms, site, mode, dest, ref_host
FROM logs ORDER BY ts DESC LIMIT 50;
```

**Database today/month.** `call_logs` grows one row per API call. Trim with:

```sql
-- aggregation pipeline in mongosh
db.call_logs.deleteMany({ timestamp: { $lt: new Date(Date.now() - 90*864e5) } })
```

**Rollback.**

* Render: *Deploys → previous deploy → Rollback*. Nothing in Mongo is schema-versioned,
  so a rollback is safe; new columns are additive.
* Worker: Cloudflare keeps every version — *Workers → Deployments → Rollback*, or
  `npx wrangler rollback`.
* Worker schema: the Worker applies `CREATE TABLE IF NOT EXISTS` plus guarded
  `ALTER TABLE ADD COLUMN` on first request, so an older Worker ignores columns it does
  not know. No destructive migration exists.
* Secrets: rotating `CF_WORKER_SECRET` requires updating both sides. `SECRET_KEY` may
  be a Fernet key or a passphrase (v2 derives a key from a passphrase); changing the
  *value* still makes existing rows unreadable — decryption tries the raw key and the
  derived key, not old values. Do not rotate it casually. Rolling the code back to v1
  while `SECRET_KEY` is a passphrase makes the add-flow crash again (that was the v1
  bug); keep v2 and re-add sites if a key must change.
* **Free-tier sleep is not fixable in code.** The log shows a 6-minute window
  (13:07:44 → 13:13:43) where Render had stopped the instance. Only the 5-minute
  UptimeRobot monitor from §4.5 keeps it warm; during a real platform outage or a
  deploy, requests fail until Render starts the instance again.

### 9.1 Removing a site

**In the bot (users):** 🌐 Sites → tap the site → **🗑️ Remove Site** (next to Back on the
Developer API screen) → a confirm screen:

```
⚠️ Remove Arolinks (arolinks.com)?
───────────────

🔑 av_botz_9…h2J

Its API key stops working immediately, and calls already logged stay in
your history.
This cannot be undone.          [✅ Yes, remove] [❌ Cancel]
```

Confirm deletes the `shorteners` document by `_id` **and** `user_id` (never the key
alone), returns to the Sites list with `✅ <label> removed.` as the subtitle, and the key
is dead on the next request: `POST /api/shorten` answers `401 invalid_key` and the
compat route answers the family error. Call history is untouched. Cancelling reopens the
same site view unchanged. Confirming twice is safe — the second tap finds no site and
just returns to the list. Removing the last site lands on the normal empty screen with
➕ Add Shortener.

**From the admin chat (owner):**

```
/usersites <user_id>                 # find the key
/removesite <user_id> <api_key>      # confirm screen, then delete
/removeuser <user_id>                # deletes the user AND all their sites
```

`/removesite` is scoped to that user id; a key that belongs to someone else is refused as
“SITE NOT FOUND” and nothing is deleted. The confirmation reports how many sites the user
still has.

**Kill switch.** Set the Worker's `RETURN_POLICY=strict` to refuse every referer-less
return, or undeploy the Worker — every `/api/shorten` call then fails closed with 502
rather than handing out an unprotected link.

---

## 10. Tests

Both suites run from the project root and need no network.

```bash
# Python 3.12 in this sandbox; runtime target is 3.11.9
python3 -m venv /tmp/avvenv
/tmp/avvenv/bin/pip install python-telegram-bot==21.11.1 fastapi uvicorn motor \
    mongomock-motor pytest httpx cryptography
/tmp/avvenv/bin/python -m pytest tests -q          # test_all + test_fixes + test_remove_site

# Worker (Node 22+, real worker.js against node:sqlite)
node --experimental-sqlite worker/test_worker.mjs
```

Observed on 2026-12-02 (Python 3.12.3, Node v22.23.3, PTB 21.11.1, fastapi 0.165.0):

```
python -m pytest tests -q          86 passed (43 test_all.py + 28 test_fixes.py
                                             + 15 test_remove_site.py)
node --experimental-sqlite worker/test_worker.mjs   84/84 PASS, 0 FAIL
```

v3 added 15 Python tests (`tests/test_remove_site.py`) and 19 worker assertions
(referer-less default + switch parsing + retry href + denial statuses + favicon).

`tests/test_fixes.py` covers: compat success (JSON and bare-URL text), invalid key,
bad URL, provider down, Worker down, the `GET /api/shorten` alias, POST unchanged,
format defaulting, counters + `call_logs` rows for compat calls; the generic probe
success/family-error/NOT_FAMILY/UNREACHABLE paths, named adapters still detected
first, generic absent from the picker, generic label rendering; SECRET_KEY passphrase
round-trip, raw-key rows, raw-then-derived decryption, corrupt ciphertext, no secret in
logs; `/health` GET + HEAD shape, 503 when Mongo is down, uptime growth, the one-time
self-test line; bot startup retrying through three `TimedOut`s, giving up cleanly, and
the app still starting when it never succeeds; and the editMessageText helper
(not-modified ignored, other BadRequest falls back to a fresh message).

Python suite covers: registration, add success/failure/cancel/duplicate, multi-site,
developer view per site, `/api/shorten` success + 401 + 400 + provider 500 + timeout +
worker down + protect-down, counters and log rows, statistics, history/logs pagination
and clamping, empty states, settings persistence, live security screen and its fallback,
admin dashboard/users/usersites/removesite/removeuser/stats, refusals for non-owners and
groups, `/health` 200 and 503, webhook secret + dispatch, every adapter failure mode,
Worker client contract, and key encryption/masking/no-leak.

`tests/test_remove_site.py` covers: the 🗑️ button and its own keyboard row, the confirm
screen copy (label, domain, masked `av_botz_…` hint, full key never printed, warning,
irreversible, call history kept), cancel changing nothing, confirm deleting exactly one
site while other sites and `call_logs` survive, the key 401ing on `POST /api/shorten`
and being refused by the compat route immediately after, the normal empty screen after
the last site, double-tap idempotency, a group chat being refused, admin `/removesite`
(user scoping + remaining-sites count + confirm-first), and `/removeuser` still
cascading the user's shorteners.

Worker suite covers: health, shared-secret auth on all three admin routes, grant/protect
shapes, landing cookie/session, claim + Turnstile pass/fail, cookie/UA binding, `/finish`
single use, legit Chrome return, pasted URL, headerless, app-scheme referer, dwell floor,
referer-less allow/deny, strict policy, HMAC token tampering, two-strike burn, single-use
replay, concurrent redemption (exactly one 302), unknown slug/grant, status payload,
the v3 default (unset = allow) and the allow/deny value parsing, the dwell floor on the
new default, the retry href resolving to the public landing slug (and that href answering
200, not 404), denial pages answering 403 with “Link not found” still 404 and “Link
expired” still 410, and `/favicon.ico` answering 204.

---

## 11. Deliberate design notes

* The backend, not the Worker, calls the shortener: API keys stay in Mongo, any provider
  works, and the Worker stays a small gate.
* `shortener_name` stores the provider **label** (shown everywhere) while `provider_id`
  stores the adapter id — renaming a label never breaks saved sites.
* Logs and history are separate views over one collection: history shows successes,
  logs shows every attempt including the failure reason.
* `ALLOW_EMPTY_REFERER` is read only in `legacy` mode and can never pass on its own; a
  header-less request is denied in every policy.
* The Worker's schema self-migrates, so a first deploy against an empty D1 works with no
  manual SQL step.

---

## 12. Limitations (honest)

* **No live provider calls in tests.** Every adapter was checked against the real hosts on
  2026-12-01 for authentication errors only; a real success response was never observed
  (no paid/test keys were used). The success parsers follow the documented family
  contract and accept several key spellings, but a provider that changes its success
  shape can still break that adapter.
* **Shortest's contract is assumed.** `shortest.io` is a parked domain for sale and has no
  API documentation; the adapter uses the family shape and is marked `assumed`.
* **`gplinks.co` is not supported**: it answers datacenter IPs with a Cloudflare
  challenge. Use `gplinks.com` / `gplinks.in`.
* **Liteshort is manual-only**: self-hosted instances live on arbitrary domains, so
  detection cannot guess them; the user picks it from the list. Its auth is
  `user:password` (Basic) — instances that disabled auth ignore it.
* **No real Telegram run**: handlers are exercised with stub updates and a recording bot;
  webhook dispatch is verified against a fake application object, not Telegram's servers.
  The first real deploy is still the first time real updates are processed. The
  startup retry is proven against a stub application that raises `TimedOut`; real
  Telegram cold-start behaviour (and how fast it recovers) is not observed.
* **The compat endpoint was proven against the real AD-FILE-SHARE client** (its
  `shortener._shorten_with` was pointed at this ASGI app with mocked provider/Worker
  traffic): both the `/api/shorten` base it already stored and `/api/shorten/compat`
  returned the protected URL, a bad key returned `None`, and a 500/error provider
  returned `None`. No live Telegram, Turnstile, Render or real provider call was made.
* **No live UptimeRobot monitor.** §4.5 documents the exact settings; whether Render
  actually keeps the instance warm with a 5-minute ping can only be confirmed after
  the monitor exists.
* **The generic probe can be fooled.** A host that answers `200` with a family-looking
  JSON body is accepted; a real family API that returns HTTP 500 or an HTML
  interstitial/wall is rejected as NOT_FAMILY. Treat it as a format check, not proof
  that the site will keep working.
* **No Cloudflare deploy**: the Worker runs under a Node `node:sqlite` D1 shim in tests.
  Real D1 behaviour (limits, latency, `PRAGMA` availability) is unproven; schema upgrades
  are written defensively but not exercised against production D1.
* **Turnstile is mocked** in tests (both pass and fail). Real widget behaviour in mobile
  webviews is unproven.
* **Dwell is a floor, not proof.** A patient attacker who opens the shortener elsewhere,
  waits out `MIN_DWELL_SECONDS`, then returns from a real page still looks identical to a
  real visitor. There is no provider-side proof that a completion was paid.
* **Referer-less returns are a deliberate trade-off, now the default.** Most shortener
  providers strip the `Referer` on the return redirect, so `RETURN_NO_REFERER` defaults to
  `allow` (§8.1); without it every real visitor dies at the last step. The cost is that an
  app/webview click driven through a real browser looks identical to a provider return.
  `RETURN_NO_REFERER=deny` or `RETURN_POLICY=strict` closes that door at the cost of those
  real users. The dwell floor is what keeps this from being a free bypass.
* **Turnstile must be configured as a pair.** With `TURNSTILE_SECRET` set and
  `TURNSTILE_SITEKEY` missing, `/api/claim` answers `503 turnstile_misconfigured` on
  purpose (it never silently downgrades). `POST /api/status` reports
  `turnstile_misconfigured`.
* **`SECRET_KEY` is not rotatable in place.** Rotating the value orphans stored
  shortener keys; affected users must re-add their site (the API returns
  `credential_error`). A passphrase is accepted and derived with SHA-256 — convenient,
  but a real Fernet key is stronger; use one when you can.
* **One process.** Webhook processing is in-process background tasks; at high update
  volume a queue would be needed.

---

## 13. Troubleshooting

| Symptom | Check |
|---|---|
| `/api/shorten` always 502 `worker_unavailable` | `CF_WORKER_URL`, `CF_WORKER_SECRET` vs the Worker's `SHARED_SECRET`; `GET /api/health` on the Worker |
| 502 `provider_error` for every call | the site's key was revoked upstream, or the domain is not the provider's API host |
| Bot silent | `GET /health` → `"bot"` (`error` means Telegram was unreachable at boot and the retry task is working on it); `getWebhookInfo` → `last_error_message`; `WEBHOOK_SECRET` must match what startup registered |
| AD bot logs `HTTP=405` on `/api/shorten` | that was v1; v2 answers `GET /api/shorten` and `GET /api/shorten/compat` |
| Security screen says “unreachable” | Worker down/redeploying, or `CF_WORKER_URL` wrong |
| Claim always fails with `captcha_failed` | Turnstile keys mismatched, or the widget domain does not include the Worker host |
| Visitors see “Link needs one more step” after the shortener | a `/finish2` denial. `SELECT reason, detail FROM logs WHERE kind LIKE 'finish2%' ORDER BY ts DESC` — `refererless_not_allowed` means `RETURN_NO_REFERER=deny` on an old deploy: redeploy v3 (default allow) or unset the var. `dwell_too_short` means `MIN_DWELL_SECONDS` is too high for the provider |
| “Invalid API key” for a key that looks right | keys are case-sensitive; a single changed character is a different (invalid) key |

### Boot behaviour

**Mongo is still fail-fast:** the service creates its indexes (including the two unique
ones) before accepting traffic and exits if MongoDB is unreachable at boot. A Render
deploy that dies at boot means Atlas was not reachable from Render — fix network access
and redeploy. This is deliberate: without the unique indexes two sites could share a
customer API key.

**Telegram is not.** Before v2, one `TimedOut` inside `application.initialize()` in the
lifespan made uvicorn exit (`Application startup failed. Exiting.`), so the service was
down and UptimeRobot had nothing to reach. Now:

1. `initialize()` + `start()` are retried 5 times with exponential backoff
   (1 s → 2 s → 4 s → 8 s → 16 s).
2. If all attempts fail, the process keeps serving HTTP, `/health` reports
   `"bot": "error"`, and a background task retries every 60 s. On success it registers
   the webhook and flips `/health` to `"bot": "ok"`.
3. A webhook registration failure is logged and retried the same way — it never takes
   the process down. `/webhook` still answers `{"ok": true}` immediately while the bot
   is starting.

A bad `SECRET_KEY` can no longer crash a handler either: a passphrase is derived into a
Fernet key (see §5.1), and the add-flow keeps working.
