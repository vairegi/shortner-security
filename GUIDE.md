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
│   ├── adapters/         arolinks, mdiskshort, gplinks, atlinks, shortest, liteshort
├── worker_client.py      Worker HTTP client (grant / protect / status / health)
├── admin.py              owner-only commands and confirmations
├── utils.py              env, escaping, keys, Fernet, URL checks, HTTP factory
├── ui.py                 every screen: copy, boxes, keyboards, empty states
├── worker/
│   ├── worker.js         Cloudflare Worker (D1, Turnstile, return binding)
│   ├── schema.sql        D1 schema (also applied by the Worker itself)
│   └── test_worker.mjs   real worker.js against node:sqlite (65 assertions)
├── tests/test_all.py     43 end-to-end tests (FastAPI + PTB + adapters, mocked I/O)
├── requirements.txt
├── runtime.txt           python-3.11.9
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
RETURN_NO_REFERER   = "allow"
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
* Runtime: Python 3.11 (`runtime.txt` pins `python-3.11.9`).
* Build: `pip install -r requirements.txt`
* Start: `uvicorn main:app --host 0.0.0.0 --port $PORT`
* Health check path: `/health`
* Add every variable from §5.4.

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
| `SECRET_KEY` | yes | `…` | Fernet key that encrypts shortener API keys at rest |
| `REQUEST_TIMEOUT_SECONDS` | no | `15` | outbound HTTP timeout |

¹ Required in production. Without them the service still runs (useful for API-only
testing) but no webhook is registered.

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
| `RETURN_NO_REFERER` | no | `deny` | `allow` lets a referer-less navigation pass (nav_only) |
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

### `GET /health`

`200` with `{"service":"avbypass-bot","status":"ok","database":"connected", "worker_configured":true}`.
`503` when the Mongo round-trip fails (`"database":"unreachable"`).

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
| 7 | no Referer, `cross-site`/`same-site` + navigate/document + dwell | pass only with `RETURN_NO_REFERER=allow` (nav_only) |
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
* Secrets: rotating `CF_WORKER_SECRET` requires updating both sides; rotating
  `SECRET_KEY` makes existing shortener keys unreadable (users must re-add their site) —
  do not rotate it casually.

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
/tmp/avvenv/bin/python -m pytest tests/test_all.py -v

# Worker (Node 22+, real worker.js against node:sqlite)
node --experimental-sqlite worker/test_worker.mjs
```

Observed on 2026-12-01 (Python 3.12.3, Node v22.23.3, PTB 21.11.1, fastapi 0.165.0):

```
tests/test_all.py ................ 43 passed
worker/test_worker.mjs            65/65 PASS, 0 FAIL
```

Python suite covers: registration, add success/failure/cancel/duplicate, multi-site,
developer view per site, `/api/shorten` success + 401 + 400 + provider 500 + timeout +
worker down + protect-down, counters and log rows, statistics, history/logs pagination
and clamping, empty states, settings persistence, live security screen and its fallback,
admin dashboard/users/usersites/removesite/removeuser/stats, refusals for non-owners and
groups, `/health` 200 and 503, webhook secret + dispatch, every adapter failure mode,
Worker client contract, and key encryption/masking/no-leak.

Worker suite covers: health, shared-secret auth on all three admin routes, grant/protect
shapes, landing cookie/session, claim + Turnstile pass/fail, cookie/UA binding, `/finish`
single use, legit Chrome return, pasted URL, headerless, app-scheme referer, dwell floor,
referer-less allow/deny, strict policy, HMAC token tampering, two-strike burn, single-use
replay, concurrent redemption (exactly one 302), unknown slug/grant, and status payload.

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
  The first real deploy is still the first time real updates are processed.
* **No Cloudflare deploy**: the Worker runs under a Node `node:sqlite` D1 shim in tests.
  Real D1 behaviour (limits, latency, `PRAGMA` availability) is unproven; schema upgrades
  are written defensively but not exercised against production D1.
* **Turnstile is mocked** in tests (both pass and fail). Real widget behaviour in mobile
  webviews is unproven.
* **Dwell is a floor, not proof.** A patient attacker who opens the shortener elsewhere,
  waits out `MIN_DWELL_SECONDS`, then returns from a real page still looks identical to a
  real visitor. There is no provider-side proof that a completion was paid.
* **Referer-less returns are a policy choice.** `RETURN_NO_REFERER=allow` keeps
  in-app-browser visitors working but accepts any referer-less cross-site navigation that
  also waited the floor; `strict` closes that door at the cost of some real users.
* **Turnstile must be configured as a pair.** With `TURNSTILE_SECRET` set and
  `TURNSTILE_SITEKEY` missing, `/api/claim` answers `503 turnstile_misconfigured` on
  purpose (it never silently downgrades). `POST /api/status` reports
  `turnstile_misconfigured`.
* **`SECRET_KEY` is not rotatable in place.** Rotating it orphans stored shortener keys;
  affected users must re-add their site (the API returns `credential_error`).
* **One process.** Webhook processing is in-process background tasks; at high update
  volume a queue would be needed.

---

## 13. Troubleshooting

| Symptom | Check |
|---|---|
| `/api/shorten` always 502 `worker_unavailable` | `CF_WORKER_URL`, `CF_WORKER_SECRET` vs the Worker's `SHARED_SECRET`; `GET /api/health` on the Worker |
| 502 `provider_error` for every call | the site's key was revoked upstream, or the domain is not the provider's API host |
| Bot silent | `getWebhookInfo` → `last_error_message`; `WEBHOOK_SECRET` must match what startup registered |
| Security screen says “unreachable” | Worker down/redeploying, or `CF_WORKER_URL` wrong |
| Claim always fails with `captcha_failed` | Turnstile keys mismatched, or the widget domain does not include the Worker host |
| Visitors stuck after the shortener | the provider must keep the Referer; if it strips it, set `RETURN_NO_REFERER=allow` and keep the dwell floor |
| “Invalid API key” for a key that looks right | keys are case-sensitive; a single changed character is a different (invalid) key |

### Boot behaviour

Startup is fail-fast on purpose: the service creates its indexes (including the two
unique ones) before accepting traffic and exits if MongoDB is unreachable. A Render
deploy that dies at boot means Atlas was not reachable from Render — fix network access
and redeploy. This is deliberate: without the unique indexes two sites could share a
customer API key.
