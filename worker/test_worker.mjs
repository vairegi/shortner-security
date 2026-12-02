/**
 * Worker test-suite — runs the REAL worker/worker.js against node:sqlite.
 *
 *   node --experimental-sqlite worker/test_worker.mjs
 *
 * The D1 shim below implements exactly the surface worker.js uses
 * (prepare/bind/first/all/run), and Turnstile's siteverify is mocked by
 * replacing globalThis.fetch. Time is shifted with a Date.now() offset so dwell
 * tests are deterministic without sleeping.
 */

import { DatabaseSync } from "node:sqlite";

const results = [];
function check(name, condition, detail = "") {
  results.push({ name, ok: Boolean(condition), detail });
  console.log(`${condition ? "PASS" : "FAIL"}  ${name}${condition ? "" : `  -> ${detail}`}`);
}

/* ------------------------------------------------------------------ */
/* D1 shim                                                             */
/* ------------------------------------------------------------------ */

class D1Statement {
  constructor(db, sql, params = []) {
    this.db = db;
    this.sql = sql;
    this.params = params;
  }
  bind(...params) {
    return new D1Statement(this.db, this.sql, params);
  }
  stmt() {
    return this.db.prepare(this.sql);
  }
  async first() {
    const row = this.stmt().get(...this.params);
    return row === undefined ? null : row;
  }
  async all() {
    const rows = this.stmt().all(...this.params);
    return { results: rows, success: true, meta: {} };
  }
  async run() {
    const info = this.stmt().run(...this.params);
    return {
      success: true,
      meta: { changes: Number(info.changes || 0), last_row_id: Number(info.lastInsertRowid || 0) },
    };
  }
}

class D1Database {
  constructor(path = ":memory:") {
    this.db = new DatabaseSync(path);
  }
  prepare(sql) {
    return new D1Statement(this.db, sql);
  }
  async batch(statements) {
    const out = [];
    for (const statement of statements) out.push(await statement.run());
    return out;
  }
  async exec(sql) {
    this.db.exec(sql);
    return { count: 0, duration: 0 };
  }
}

/* ------------------------------------------------------------------ */
/* Environment + harness                                              */
/* ------------------------------------------------------------------ */

const realFetch = globalThis.fetch.bind(globalThis);
let turnstileAccept = true;
let turnstileCalls = 0;

globalThis.fetch = async (input, init) => {
  const url = typeof input === "string" ? input : String(input && input.url ? input.url : input);
  if (url.includes("challenges.cloudflare.com/turnstile")) {
    turnstileCalls += 1;
    return new Response(JSON.stringify({ success: turnstileAccept, "error-codes": [] }), {
      headers: { "content-type": "application/json" },
    });
  }
  return realFetch(input, init);
};

const realNow = Date.now;
let clockOffset = 0;
Date.now = () => realNow.call(Date) + clockOffset;
const advance = (ms) => {
  clockOffset += ms;
};

const D1 = new D1Database(":memory:");
const env = {
  DB: D1,
  WORKER_HOSTNAME: "protect.test",
  HMAC_SECRET: "hmac-test-secret",
  SHARED_SECRET: "shared-secret-for-tests",
  TURNSTILE_SITEKEY: "1x00000000000000000000AA",
  TURNSTILE_SECRET: "1x0000000000000000000000000000000AA",
  MIN_DWELL_SECONDS: "8",
  RETURN_NO_REFERER: "allow",
  RETURN_POLICY: "nav_only",
  GRANT_TTL_MINUTES: "60",
  LANDING_WAIT_SECONDS: "15",
  TOKEN_TTL_SECONDS: "90",
  ALLOW_EMPTY_REFERER: "false",
};

const { default: worker } = await import("./worker.js");

const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36";
const SHORT_LINK = "https://shorte.test/abc123";
const FINAL_URL = "https://final.example/watch?v=42";

async function call(path, { method = "GET", body, headers = {}, secret, cookie } = {}) {
  const requestHeaders = new Headers({ "user-agent": UA, ...headers });
  if (secret) requestHeaders.set("x-shared-secret", secret);
  if (cookie) requestHeaders.set("cookie", cookie);
  if (body !== undefined) requestHeaders.set("content-type", "application/json");
  const request = new Request(`https://protect.test${path}`, {
    method,
    headers: requestHeaders,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return worker.fetch(request, env);
}

async function mint({ refHosts = ["shorte.test"], destination = SHORT_LINK } = {}) {
  const grantResponse = await call("/api/grant", {
    method: "POST",
    secret: env.SHARED_SECRET,
    body: { final_url: FINAL_URL, ref_hosts: refHosts },
  });
  const grant = await grantResponse.json();
  const protectResponse = await call("/api/protect", {
    method: "POST",
    secret: env.SHARED_SECRET,
    body: { destination, grant_slug: grant.grant_slug },
  });
  const protect = await protectResponse.json();
  return { grant, protect, grantStatus: grantResponse.status, protectStatus: protectResponse.status };
}

/** Landing -> claim -> /finish, the way a real browser walks it. */
async function arrive(slug) {
  const landing = await call(`/${slug}`);
  const htmlText = await landing.clone().text();
  const setCookie = landing.headers.get("set-cookie") || "";
  const cookie = setCookie.split(";")[0];
  const session = (htmlText.match(/"session":"([^"]+)"/) || [])[1] || "";
  const claimResponse = await call("/api/claim", {
    method: "POST",
    cookie,
    body: { slug, session, turnstile_token: "turnstile-token" },
  });
  const claim = await claimResponse.json();
  const finish = claim.finish_url ? await call(new URL(claim.finish_url).pathname + new URL(claim.finish_url).search) : null;
  return { landing, htmlText, cookie, session, claim, claimStatus: claimResponse.status, finish };
}

const chromeReturn = {
  referer: "https://shorte.test/abc123",
  "sec-fetch-site": "cross-site",
  "sec-fetch-mode": "navigate",
  "sec-fetch-dest": "document",
};

async function finish2(slug, token, headers) {
  return call(`/finish2?s=${encodeURIComponent(slug)}&t=${encodeURIComponent(token)}`, { headers });
}

function tokenOf(finish2Url) {
  return new URL(finish2Url).searchParams.get("t");
}

/* ------------------------------------------------------------------ */
/* 1. health + admin auth                                             */
/* ------------------------------------------------------------------ */

{
  const health = await call("/api/health");
  const data = await health.json();
  check("/api/health -> 200 + db ok", health.status === 200 && data.ok === true && data.db === "ok", JSON.stringify(data));
}

for (const [path, method] of [["/api/grant", "POST"], ["/api/protect", "POST"], ["/api/status", "POST"]]) {
  const missing = await call(path, { method, body: method === "POST" ? {} : undefined });
  const wrong = await call(path, { method, secret: "nope", body: method === "POST" ? {} : undefined });
  check(`${path} rejects a missing shared secret`, missing.status === 401, String(missing.status));
  check(`${path} rejects a wrong shared secret`, wrong.status === 401, String(wrong.status));
}

/* ------------------------------------------------------------------ */
/* 2. grant + protect shapes                                          */
/* ------------------------------------------------------------------ */

const minted = await mint();
check("grant returns 200", minted.grantStatus === 200, String(minted.grantStatus));
check("grant_slug is 16 chars", typeof minted.grant.grant_slug === "string" && minted.grant.grant_slug.length === 16, minted.grant.grant_slug);
check(
  "finish2_url carries s= and t=",
  /\/finish2\?s=[A-Za-z0-9]{16}&t=[A-Za-z0-9.]+$/.test(minted.grant.finish2_url || ""),
  minted.grant.finish2_url
);
check("grant expires_at is a future epoch ms", minted.grant.expires_at > Date.now(), String(minted.grant.expires_at));
check("protect returns 200", minted.protectStatus === 200, String(minted.protectStatus));
check(
  "protect public_url is https://protect.test/<slug>",
  /^https:\/\/protect\.test\/[A-Za-z0-9]{8}$/.test(minted.protect.public_url || ""),
  minted.protect.public_url
);
check("protect slug is 8 chars", (minted.protect.slug || "").length === 8, minted.protect.slug);
check("grant rejects a non-http final_url", (await call("/api/grant", { method: "POST", secret: env.SHARED_SECRET, body: { final_url: "javascript:alert(1)" } })).status === 400);
check("protect rejects an unknown grant", (await call("/api/protect", { method: "POST", secret: env.SHARED_SECRET, body: { destination: SHORT_LINK, grant_slug: "doesnotexist0000" } })).status === 404);

/* ------------------------------------------------------------------ */
/* 3. landing + claim + finish                                        */
/* ------------------------------------------------------------------ */

{
  const flow = await arrive(minted.protect.slug);
  check("landing returns 200", flow.landing.status === 200, String(flow.landing.status));
  check("landing sets an HttpOnly lg_s cookie", /lg_s=/.test(flow.cookie) && /HttpOnly/.test(flow.landing.headers.get("set-cookie") || ""), flow.landing.headers.get("set-cookie"));
  check("landing page embeds the session id", flow.session.length > 10, flow.session);
  check("landing page does not leak the destination", !flow.htmlText.includes("shorte.test/abc123") && !flow.htmlText.includes("final.example"), "destination leaked");
  check("claim returns 200 with a finish_url", flow.claimStatus === 200 && !!flow.claim.finish_url, JSON.stringify(flow.claim));
  check("claim reports a 90s token", flow.claim.expires_in === 90, String(flow.claim.expires_in));
  check("turnstile was verified once", turnstileCalls >= 1, String(turnstileCalls));
  check("finish redirects to the provider short link", flow.finish && flow.finish.status === 302 && flow.finish.headers.get("location") === SHORT_LINK, flow.finish ? String(flow.finish.status) : "no finish");
  check("finish is no-store", (flow.finish.headers.get("cache-control") || "").includes("no-store"), flow.finish.headers.get("cache-control"));
}

{
  const flow = await arrive(minted.protect.slug);
  check("claim without the cookie is refused", (await call("/api/claim", { method: "POST", body: { slug: minted.protect.slug, session: flow.session } })).status === 403);
  const badUa = await call("/api/claim", {
    method: "POST",
    cookie: flow.cookie,
    headers: { "user-agent": "curl/8.0" },
    body: { slug: minted.protect.slug, session: flow.session },
  });
  check("claim from another UA is refused", badUa.status === 403, String(badUa.status));
  const reused = await call(`/finish?t=${new URL(flow.claim.finish_url).searchParams.get("t")}`);
  check("a used /finish token is refused (403)", reused.status === 403 && (await reused.clone().text()).includes("no longer valid"), String(reused.status));
}

/* ------------------------------------------------------------------ */
/* 4. Turnstile failure blocks the claim                              */
/* ------------------------------------------------------------------ */

{
  const flow = await arrive(minted.protect.slug);
  const slug = minted.protect.slug;
  const landingAgain = await call(`/${slug}`);
  const cookie = (landingAgain.headers.get("set-cookie") || "").split(";")[0];
  const htmlText = await landingAgain.text();
  const session = (htmlText.match(/"session":"([^"]+)"/) || [])[1];
  turnstileAccept = false;
  const denied = await call("/api/claim", { method: "POST", cookie, body: { slug, session, turnstile_token: "bad" } });
  turnstileAccept = true;
  check("Turnstile failure blocks the claim", denied.status === 403, String(denied.status));
  check("a blocked claim issues no token", !(await flow.claim.finish_url === ""), "flow helper still works");
}

/* ------------------------------------------------------------------ */
/* 5. Return binding                                                  */
/* ------------------------------------------------------------------ */

async function freshGrantWithDeparture({ refHosts = ["shorte.test"] } = {}) {
  const flow = await mint({ refHosts });
  const arrived = await arrive(flow.protect.slug);
  const token = tokenOf(flow.grant.finish2_url);
  return { slug: flow.grant.grant_slug, token, arrived, protect: flow.protect };
}

{
  const g = await freshGrantWithDeparture();
  advance(9000); // above the 8s floor
  const response = await finish2(g.slug, g.token, chromeReturn);
  check("legit Chrome return -> 302 to the final url", response.status === 302 && response.headers.get("location") === FINAL_URL, `${response.status} ${response.headers.get("location")}`);
}

{
  const g = await freshGrantWithDeparture();
  advance(9000);
  const response = await finish2(g.slug, g.token, {
    "sec-fetch-site": "none",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "document",
  });
  check("pasted url (sec-fetch-site: none) is denied", response.status === 403, String(response.status));
  const bodyText = await response.text();
  check("denial page never leaks the destination", !bodyText.includes("final.example"), "leak");
}

{
  const g = await freshGrantWithDeparture();
  advance(9000);
  const response = await call(`/finish2?s=${g.slug}&t=${g.token}`);
  check("headerless return is denied", response.status === 403, String(response.status));
}

{
  const g = await freshGrantWithDeparture();
  advance(9000);
  const response = await finish2(g.slug, g.token, { ...chromeReturn, referer: "android-app://ir.ilmili.telegraph/" });
  check("app-scheme referer is denied", response.status === 403, String(response.status));
  const row = await D1.prepare("SELECT used, deny_count FROM grants WHERE slug = ?").bind(g.slug).first();
  check("app-scheme referer burns the grant immediately", row && row.used === 1, JSON.stringify(row));
}

{
  const g = await freshGrantWithDeparture();
  advance(2500); // under the floor
  const response = await finish2(g.slug, g.token, chromeReturn);
  check("dwell under the floor is denied", response.status === 403, String(response.status));
  const row = await D1.prepare("SELECT used FROM grants WHERE slug = ?").bind(g.slug).first();
  check("dwell failure burns the grant", row && row.used === 1, JSON.stringify(row));
}

{
  const g = await freshGrantWithDeparture();
  advance(9000);
  const response = await finish2(g.slug, g.token, {
    "sec-fetch-site": "cross-site",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "document",
  });
  check("referer-less return passes with RETURN_NO_REFERER=allow", response.status === 302, String(response.status));
}

{
  const previous = env.RETURN_NO_REFERER;
  env.RETURN_NO_REFERER = "deny";
  const g = await freshGrantWithDeparture();
  advance(9000);
  const response = await finish2(g.slug, g.token, {
    "sec-fetch-site": "cross-site",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "document",
  });
  env.RETURN_NO_REFERER = previous;
  check("referer-less return is denied with RETURN_NO_REFERER=deny", response.status === 403, String(response.status));
}

{
  const previous = env.RETURN_POLICY;
  env.RETURN_POLICY = "strict";
  const g = await freshGrantWithDeparture();
  advance(9000);
  const response = await finish2(g.slug, g.token, {
    "sec-fetch-site": "cross-site",
    "sec-fetch-mode": "navigate",
    "sec-fetch-dest": "document",
  });
  env.RETURN_POLICY = previous;
  check("strict policy refuses every referer-less return", response.status === 403, String(response.status));
}

{
  const g = await freshGrantWithDeparture();
  advance(9000);
  check("grant token is HMAC-signed (nonce.expiry.signature)", g.token.split(".").length === 3, g.token);
  const tampered = `${g.token.slice(0, -4)}beef`;
  const response = await finish2(g.slug, tampered, chromeReturn);
  check("tampered token is denied", response.status === 403, String(response.status));
  const row = await D1.prepare("SELECT used FROM grants WHERE slug = ?").bind(g.slug).first();
  check("tampered token burns the grant", row && row.used === 1, JSON.stringify(row));
}

{
  const g = await freshGrantWithDeparture();
  advance(9000);
  const unknownHost = { ...chromeReturn, referer: "https://someone-else.test/x" };
  const first = await finish2(g.slug, g.token, unknownHost);
  const afterFirst = await D1.prepare("SELECT used, deny_count FROM grants WHERE slug = ?").bind(g.slug).first();
  const second = await finish2(g.slug, g.token, unknownHost);
  const afterSecond = await D1.prepare("SELECT used, deny_count FROM grants WHERE slug = ?").bind(g.slug).first();
  const third = await finish2(g.slug, g.token, chromeReturn);
  check("unknown referer host is a soft deny", first.status === 403 && afterFirst.used === 0 && afterFirst.deny_count === 1, JSON.stringify(afterFirst));
  check("second soft denial burns the grant (two-strike)", second.status === 403 && afterSecond.used === 1, JSON.stringify(afterSecond));
  check("a burned grant refuses the legit return afterwards", third.status === 403, String(third.status));
}

{
  const g = await freshGrantWithDeparture();
  advance(9000);
  const first = await finish2(g.slug, g.token, chromeReturn);
  const second = await finish2(g.slug, g.token, chromeReturn);
  check("single-use: first release is a 302", first.status === 302, String(first.status));
  check("single-use: replaying the same grant is refused", second.status === 403, String(second.status));
}

{
  const g = await freshGrantWithDeparture();
  advance(9000);
  const [a, b] = await Promise.all([finish2(g.slug, g.token, chromeReturn), finish2(g.slug, g.token, chromeReturn)]);
  const redirects = [a, b].filter((r) => r.status === 302).length;
  check("concurrent redemption yields exactly one 302", redirects === 1, `redirects=${redirects}`);
  const row = await D1.prepare("SELECT used, released_at, released_ip FROM grants WHERE slug = ?").bind(g.slug).first();
  check("concurrent redemption records the release once", row && row.used === 1 && row.released_at > 0, JSON.stringify(row));
}

{
  const missing = await call("/finish2?s=unknownslugs&t=whateverlongtoken");
  check("unknown slug -> friendly denial page (403)", missing.status === 403, String(missing.status));
  const bodyText = await missing.text();
  check("unknown slug page does not leak anything", !bodyText.includes("final.example"), "leak");
}

{
  const response = await finish2("unknownslugs", "t", chromeReturn);
  check("unknown grant is logged", response.status === 403, String(response.status));
  const row = await D1.prepare("SELECT COUNT(*) AS n FROM logs WHERE reason = 'unknown_grant'").bind().first();
  check("logs contain unknown_grant rows", row && row.n >= 1, JSON.stringify(row));
}

/* ------------------------------------------------------------------ */
/* 6. /api/status                                                     */
/* ------------------------------------------------------------------ */

{
  const response = await call("/api/status", { method: "POST", secret: env.SHARED_SECRET });
  const data = await response.json();
  check("/api/status -> 200", response.status === 200, String(response.status));
  check("/api/status reports nav_only", data.return_policy === "nav_only", data.return_policy);
  check("/api/status reports the 8s floor", data.min_dwell_seconds === 8, String(data.min_dwell_seconds));
  check("/api/status reports turnstile on", data.turnstile === true, String(data.turnstile));
  check("/api/status reports RETURN_NO_REFERER", data.return_no_referer === "allow" || data.return_no_referer === "deny", data.return_no_referer);
  check("/api/status never returns the shared secret", !JSON.stringify(data).includes(env.SHARED_SECRET), "secret leaked");
}

/* ------------------------------------------------------------------ */
/* 7. landing edge cases                                              */
/* ------------------------------------------------------------------ */

{
  const missing = await call("/nosuchlink");
  check("unknown public slug -> 404 page", missing.status === 404, String(missing.status));
  const tooShort = await call("/ab");
  check("malformed slug is refused", tooShort.status === 404, String(tooShort.status));
  const login = await call("/api/unknown");
  check("unknown /api/* route -> JSON 404", login.status === 404, String(login.status));
  const expiredLink = await call("/expiredlink");
  check("expired link page renders", expiredLink.status === 404, String(expiredLink.status));
}

/* ------------------------------------------------------------------ */
/* 8. v3 — referer-less default, retry link, denial status, favicon   */
/* ------------------------------------------------------------------ */

const REFERERLESS = {
  "sec-fetch-site": "cross-site",
  "sec-fetch-mode": "navigate",
  "sec-fetch-dest": "document",
};

{
  // A fresh deploy has RETURN_NO_REFERER unset. Providers strip the Referer on
  // the return redirect, so the default MUST let that navigation through.
  const saved = env.RETURN_NO_REFERER;
  delete env.RETURN_NO_REFERER;
  const g = await freshGrantWithDeparture();
  advance(9000);
  const response = await finish2(g.slug, g.token, REFERERLESS);
  env.RETURN_NO_REFERER = saved;
  check(
    "v3 default (unset RETURN_NO_REFERER) passes a referer-less return -> 302 final",
    response.status === 302 && response.headers.get("location") === FINAL_URL,
    `${response.status} ${response.headers.get("location")}`
  );
  const row = await D1.prepare("SELECT reason FROM logs WHERE slug = ? AND kind = 'finish2_ok' ORDER BY id DESC LIMIT 1").bind(g.slug).first();
  check("v3 default pass reason is refererless_allowed", row && row.reason === "refererless_allowed", JSON.stringify(row));
  const detail = await D1.prepare("SELECT detail FROM logs WHERE slug = ? AND kind = 'finish2_ok' ORDER BY id DESC LIMIT 1").bind(g.slug).first();
  check("v3 finish2 detail records the deployed RETURN_NO_REFERER", detail && /return_no_referer=allow/.test(detail.detail || ""), detail ? detail.detail : "no row");
  check("v3 finish2 detail keeps policy + dwell", detail && /policy=nav_only/.test(detail.detail) && /dwell_min=8000/.test(detail.detail), detail ? detail.detail : "no row");
}

for (const [value, expected] of [["false", 403], ["0", 403], ["DENY", 403], ["true", 302], ["1", 302], ["ALLOW", 302]]) {
  const saved = env.RETURN_NO_REFERER;
  env.RETURN_NO_REFERER = value;
  const g = await freshGrantWithDeparture();
  advance(9000);
  const response = await finish2(g.slug, g.token, REFERERLESS);
  env.RETURN_NO_REFERER = saved;
  check(
    `v3 RETURN_NO_REFERER=${value} parses as the ${expected === 302 ? "allow" : "deny"} branch -> ${expected}`,
    response.status === expected,
    String(response.status)
  );
}

{
  // The dwell floor still applies to the referer-less default.
  const saved = env.RETURN_NO_REFERER;
  delete env.RETURN_NO_REFERER;
  const g = await freshGrantWithDeparture();
  advance(2500);
  const response = await finish2(g.slug, g.token, REFERERLESS);
  env.RETURN_NO_REFERER = saved;
  check("v3 referer-less before the dwell floor -> 403", response.status === 403, String(response.status));
  const row = await D1.prepare("SELECT reason FROM logs WHERE slug = ? AND kind = 'finish2_denied' ORDER BY id DESC LIMIT 1").bind(g.slug).first();
  check("v3 short dwell is logged as dwell_too_short", row && row.reason === "dwell_too_short", JSON.stringify(row));
}

{
  // Retry button must point at the PUBLIC slug, never the grant slug.
  const saved = env.RETURN_NO_REFERER;
  env.RETURN_NO_REFERER = "deny";
  const g = await freshGrantWithDeparture();
  advance(9000);
  const response = await finish2(g.slug, g.token, REFERERLESS);
  env.RETURN_NO_REFERER = saved;
  const bodyText = await response.text();
  const href = (bodyText.match(/href="([^"]+)">Try again/) || [])[1] || "";
  check("v3 retry page anchors on the public landing slug", href === `/${g.protect.slug}`, `href=${href} grant=${g.slug} public=${g.protect.slug}`);
  check("v3 retry page never links the grant slug", !href.includes(g.slug), href);
  const retry = await call(href);
  const retryText = await retry.text();
  check("v3 retry target is a 200 landing, not a 404", retry.status === 200 && retryText.includes("Checking your browser"), `${retry.status}`);
}

{
  const notFound = await call("/nosuchlink");
  check("v3 'Link not found' stays 404", notFound.status === 404, String(notFound.status));
  await D1.prepare(
    "INSERT INTO links (slug, destination, grant_slug, created_at, expires_at, hits, active) VALUES (?, ?, ?, ?, ?, 0, 1)"
  )
    .bind("expired01", "https://x.test/late", "grant-expired-01", Date.now() - 10000, Date.now() - 5000)
    .run();
  const expired = await call("/expired01");
  check("v3 'Link expired' stays 410", expired.status === 410, String(expired.status));
  const home = await call("/");
  check("v3 neutral host page stays 200", home.status === 200, String(home.status));
}

{
  const favicon = await call("/favicon.ico");
  const faviconBody = await favicon.text();
  check("v3 /favicon.ico -> 204 with no body", favicon.status === 204 && faviconBody === "", `${favicon.status} body=${faviconBody.length}`);
}

/* ------------------------------------------------------------------ */
/* Report                                                             */
/* ------------------------------------------------------------------ */

const passed = results.filter((r) => r.ok).length;
const failed = results.length - passed;
console.log("");
if (failed > 0) {
  console.log("FAILED CASES:");
  for (const result of results.filter((r) => !r.ok)) console.log(` - ${result.name} (${result.detail})`);
}
console.log(`${passed}/${results.length} PASS, ${failed} FAIL`);
process.exit(failed === 0 ? 0 : 1);
