/**
 * Dictum Auth + Payments — Cloudflare Worker
 *
 * Routes handled (all proxied from Cloudflare Pages via _routes.json):
 *   GET  /api/auth/google              → redirect to Google consent
 *   GET  /api/auth/google/callback     → exchange code → JWT → redirect to app
 *   GET  /api/auth/me                  → return current user (reads Turso)
 *   POST /api/auth/logout              → no-op (client discards JWT)
 *   POST /api/payments/checkout        → create Stripe checkout session
 *   GET  /api/payments/portal          → redirect to Stripe billing portal
 *   POST /api/payments/webhook         → handle Stripe events, update tier
 *   GET  /api/payments/status          → return subscription status
 *
 * All compiler routes (/api/run, /api/transpile, /api/generate, etc.)
 * are forwarded to FLY_BACKEND_URL by the catch-all at the bottom.
 *
 * Env vars (set via `wrangler secret put` or Cloudflare dashboard):
 *   GOOGLE_CLIENT_ID
 *   GOOGLE_CLIENT_SECRET
 *   JWT_SECRET              (32-byte hex, generate: openssl rand -hex 32)
 *   STRIPE_SECRET_KEY       (sk_live_... or sk_test_...)
 *   STRIPE_WEBHOOK_SECRET   (whsec_...)
 *   STRIPE_PRICE_ID         (price_...)
 *   TURSO_URL               (libsql://dictum-db-xxx.turso.io)
 *   TURSO_TOKEN             (eyJ...)
 *   APP_BASE_URL            (https://dictum-lang.dev — no trailing slash)
 *   FLY_BACKEND_URL         (https://dictum-web.fly.dev)
 *
 * KV namespace binding: DICTUM_KV  (for rate-limit counters)
 */

export interface Env {
  GOOGLE_CLIENT_ID: string;
  GOOGLE_CLIENT_SECRET: string;
  JWT_SECRET: string;
  STRIPE_SECRET_KEY: string;
  STRIPE_WEBHOOK_SECRET: string;
  STRIPE_PRICE_ID: string;
  TURSO_URL: string;
  TURSO_TOKEN: string;
  APP_BASE_URL: string;
  FLY_BACKEND_URL: string;
  DICTUM_KV: KVNamespace;
}

// ─────────────────────────────────────────────────────────────────────────────
// JWT (HS256, no external library)
// ─────────────────────────────────────────────────────────────────────────────

function b64url(buf: ArrayBuffer): string {
  return btoa(String.fromCharCode(...new Uint8Array(buf)))
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");
}

function b64urlDecode(s: string): Uint8Array {
  const pad = s.length % 4 === 0 ? "" : "=".repeat(4 - (s.length % 4));
  const bin = atob(s.replace(/-/g, "+").replace(/_/g, "/") + pad);
  return new Uint8Array([...bin].map(c => c.charCodeAt(0)));
}

async function jwtSign(payload: Record<string, unknown>, secret: string, expiresIn = 86400 * 30): Promise<string> {
  const header = b64url(new TextEncoder().encode(JSON.stringify({ alg: "HS256", typ: "JWT" })).buffer as ArrayBuffer);
  const body   = b64url(new TextEncoder().encode(JSON.stringify({
    ...payload,
    iat: Math.floor(Date.now() / 1000),
    exp: Math.floor(Date.now() / 1000) + expiresIn,
  })).buffer as ArrayBuffer);
  const key = await crypto.subtle.importKey(
    "raw", new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["sign"]
  );
  const sig = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${header}.${body}`));
  return `${header}.${body}.${b64url(sig)}`;
}

async function jwtVerify(token: string, secret: string): Promise<Record<string, unknown> | null> {
  try {
    const parts = token.split(".");
    if (parts.length !== 3) return null;
    const [header, body, sig] = parts;
    const key = await crypto.subtle.importKey(
      "raw", new TextEncoder().encode(secret),
      { name: "HMAC", hash: "SHA-256" }, false, ["verify"]
    );
    const valid = await crypto.subtle.verify(
      "HMAC", key,
      b64urlDecode(sig),
      new TextEncoder().encode(`${header}.${body}`)
    );
    if (!valid) return null;
    const payload = JSON.parse(new TextDecoder().decode(b64urlDecode(body)));
    if (payload.exp < Math.floor(Date.now() / 1000)) return null;
    return payload;
  } catch { return null; }
}

// ─────────────────────────────────────────────────────────────────────────────
// Turso REST API (libsql HTTP — no native driver needed in Workers)
// ─────────────────────────────────────────────────────────────────────────────

interface TursoRow { [col: string]: string | number | null }

async function tursoQuery(env: Env, sql: string, args: (string | number | null)[] = []): Promise<TursoRow[]> {
  const url = env.TURSO_URL.replace("libsql://", "https://") + "/v2/pipeline";
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${env.TURSO_TOKEN}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      requests: [{
        type: "execute",
        stmt: {
          sql,
          args: args.map(v => v === null ? { type: "null" } : typeof v === "number" ? { type: "integer", value: String(v) } : { type: "text", value: v }),
        },
      }, { type: "close" }],
    }),
  });
  const data: any = await resp.json();
  const result = data?.results?.[0];
  if (!result || result.type === "error") return [];
  const cols: string[] = result.response?.result?.cols?.map((c: any) => c.name) ?? [];
  const rows: any[][] = result.response?.result?.rows ?? [];
  return rows.map(row => Object.fromEntries(cols.map((col, i) => [col, row[i]?.value ?? null])));
}

async function tursoExec(env: Env, sql: string, args: (string | number | null)[] = []): Promise<void> {
  await tursoQuery(env, sql, args);
}

// ─────────────────────────────────────────────────────────────────────────────
// DB helpers
// ─────────────────────────────────────────────────────────────────────────────

async function initTables(env: Env) {
  await tursoExec(env, `
    CREATE TABLE IF NOT EXISTS users (
      id                  INTEGER PRIMARY KEY AUTOINCREMENT,
      email               TEXT UNIQUE NOT NULL,
      name                TEXT,
      picture             TEXT,
      google_sub          TEXT,
      tier                TEXT DEFAULT 'free',
      tasks_today         REAL DEFAULT 0,
      tasks_reset         TEXT DEFAULT (date('now')),
      stripe_customer_id  TEXT,
      stripe_subscription TEXT,
      created_at          TEXT DEFAULT (datetime('now')),
      last_seen           TEXT DEFAULT (datetime('now'))
    )
  `);
}

async function upsertUser(env: Env, info: { email: string; name: string; picture: string; sub: string }) {
  await tursoExec(env,
    `INSERT INTO users (email, name, picture, google_sub)
     VALUES (?, ?, ?, ?)
     ON CONFLICT(email) DO UPDATE SET
       name = excluded.name,
       picture = excluded.picture,
       google_sub = excluded.google_sub,
       last_seen = datetime('now')`,
    [info.email, info.name, info.picture, info.sub]
  );
  const rows = await tursoQuery(env,
    `SELECT id, email, name, picture, tier, tasks_today, tasks_reset FROM users WHERE email = ?`,
    [info.email]
  );
  return rows[0] ?? null;
}

async function getUserByEmail(env: Env, email: string) {
  const rows = await tursoQuery(env,
    `SELECT id, email, name, picture, tier, tasks_today, tasks_reset,
            stripe_customer_id, stripe_subscription
     FROM users WHERE email = ?`,
    [email]
  );
  return rows[0] ?? null;
}

async function setUserTierByEmail(env: Env, email: string, tier: string, customerId: string, subId: string) {
  await tursoExec(env,
    `UPDATE users SET tier = ?, stripe_customer_id = ?, stripe_subscription = ? WHERE email = ?`,
    [tier, customerId, subId, email]
  );
}

async function setUserTierByCustomer(env: Env, customerId: string, tier: string) {
  await tursoExec(env,
    `UPDATE users SET tier = ?, stripe_subscription = NULL WHERE stripe_customer_id = ?`,
    [tier, customerId]
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Rate limiting (KV-backed, per user per day)
// ─────────────────────────────────────────────────────────────────────────────

const FREE_DAILY_CREDITS = 3.0;
const TASK_COST: Record<string, number> = { task: 1.0, refine: 0.5 };

async function checkAndIncrementTask(
  env: Env, email: string, tier: string, taskType = "task"
): Promise<{ allowed: boolean; used: number; limit: number }> {
  if (tier === "pro") return { allowed: true, used: 0, limit: -1 };

  const today = new Date().toISOString().slice(0, 10);   // YYYY-MM-DD UTC
  const kvKey = `ratelimit:${email}:${today}`;
  const cost  = TASK_COST[taskType] ?? 1.0;

  const raw  = await env.DICTUM_KV.get(kvKey);
  const used = raw ? parseFloat(raw) : 0.0;

  if (used + cost > FREE_DAILY_CREDITS) {
    return { allowed: false, used, limit: FREE_DAILY_CREDITS };
  }

  // Write new value, expire at end of next day (48h to avoid UTC boundary issues)
  await env.DICTUM_KV.put(kvKey, String(Math.round((used + cost) * 10) / 10), { expirationTtl: 172800 });

  // Also keep tasks_today in Turso for the /api/payments/status endpoint
  await tursoExec(env,
    `UPDATE users SET tasks_today = ?, tasks_reset = ? WHERE email = ?`,
    [Math.round((used + cost) * 10) / 10, today, email]
  );

  return { allowed: true, used: used + cost, limit: FREE_DAILY_CREDITS };
}

// ─────────────────────────────────────────────────────────────────────────────
// Google OAuth
// ─────────────────────────────────────────────────────────────────────────────

function googleAuthUrl(env: Env, state = ""): string {
  const redirectUri = `${env.APP_BASE_URL}/api/auth/google/callback`;
  const params = new URLSearchParams({
    client_id:     env.GOOGLE_CLIENT_ID,
    redirect_uri:  redirectUri,
    response_type: "code",
    scope:         "openid email profile",
    state,
    access_type:   "online",
  });
  return `https://accounts.google.com/o/oauth2/v2/auth?${params}`;
}

async function googleExchangeCode(env: Env, code: string) {
  const redirectUri = `${env.APP_BASE_URL}/api/auth/google/callback`;
  const resp = await fetch("https://oauth2.googleapis.com/token", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      code, grant_type: "authorization_code",
      client_id:     env.GOOGLE_CLIENT_ID,
      client_secret: env.GOOGLE_CLIENT_SECRET,
      redirect_uri:  redirectUri,
    }),
  });
  const data: any = await resp.json();
  if (!data.id_token) return null;
  const payload = JSON.parse(new TextDecoder().decode(b64urlDecode(data.id_token.split(".")[1])));
  return {
    email:   payload.email   ?? "",
    name:    payload.name    ?? "",
    picture: payload.picture ?? "",
    sub:     payload.sub     ?? "",
  };
}

// ─────────────────────────────────────────────────────────────────────────────
// Stripe helpers (raw fetch, no SDK)
// ─────────────────────────────────────────────────────────────────────────────

async function stripePost(env: Env, path: string, data: Record<string, string>): Promise<any> {
  const resp = await fetch(`https://api.stripe.com/v1/${path}`, {
    method: "POST",
    headers: {
      "Authorization":  `Bearer ${env.STRIPE_SECRET_KEY}`,
      "Content-Type":   "application/x-www-form-urlencoded",
    },
    body: new URLSearchParams(data),
  });
  return resp.json();
}

async function stripeGet(env: Env, path: string): Promise<any> {
  const resp = await fetch(`https://api.stripe.com/v1/${path}`, {
    headers: { "Authorization": `Bearer ${env.STRIPE_SECRET_KEY}` },
  });
  return resp.json();
}

async function verifyStripeWebhook(payload: string, sigHeader: string, secret: string): Promise<any | null> {
  try {
    const parts     = Object.fromEntries(sigHeader.split(",").map(p => p.split("=")));
    const timestamp = parts["t"];
    const v1sig     = parts["v1"];
    if (!timestamp || !v1sig) return null;
    if (Math.abs(Date.now() / 1000 - parseInt(timestamp)) > 300) return null;
    const signed = `${timestamp}.${payload}`;
    const key    = await crypto.subtle.importKey(
      "raw", new TextEncoder().encode(secret),
      { name: "HMAC", hash: "SHA-256" }, false, ["sign"]
    );
    const mac  = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(signed));
    const hex  = [...new Uint8Array(mac)].map(b => b.toString(16).padStart(2, "0")).join("");
    if (hex !== v1sig) return null;
    return JSON.parse(payload);
  } catch { return null; }
}

async function getEmailFromCustomer(env: Env, customerId: string): Promise<string> {
  if (!customerId) return "";
  const data = await stripeGet(env, `customers/${customerId}`);
  return data?.email ?? "";
}

// ─────────────────────────────────────────────────────────────────────────────
// Auth helpers
// ─────────────────────────────────────────────────────────────────────────────

async function getAuthUser(env: Env, req: Request): Promise<Record<string, unknown> | null> {
  const auth = req.headers.get("Authorization") ?? "";
  const token = auth.replace(/^Bearer\s+/i, "").trim();
  if (!token) return null;
  return jwtVerify(token, env.JWT_SECRET);
}

function requireUser(user: Record<string, unknown> | null): Response | null {
  if (!user) return json({ error: "Authentication required" }, 401);
  return null;
}

// ─────────────────────────────────────────────────────────────────────────────
// Response helpers
// ─────────────────────────────────────────────────────────────────────────────

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...corsHeaders() },
  });
}

function redirect(url: string): Response {
  return Response.redirect(url, 302);
}

function corsHeaders(): Record<string, string> {
  return {
    "Access-Control-Allow-Origin":  "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type, X-Task-Type",
  };
}

// ─────────────────────────────────────────────────────────────────────────────
// Main router
// ─────────────────────────────────────────────────────────────────────────────

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url      = new URL(request.url);
    const pathname = url.pathname;
    const method   = request.method;

    // CORS preflight
    if (method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders() });
    }

    // ── Init tables on every cold start (idempotent) ──────────────────────
    await initTables(env).catch(() => {});

    // ═════════════════════════════════════════════════════════════════════
    // AUTH ROUTES
    // ═════════════════════════════════════════════════════════════════════

    // GET /api/auth/google → redirect to Google consent
    if (pathname === "/api/auth/google" && method === "GET") {
      if (!env.GOOGLE_CLIENT_ID) return json({ error: "Auth not configured" }, 503);
      return redirect(googleAuthUrl(env, "dictum"));
    }

    // GET /api/auth/google/callback → exchange code, issue JWT, redirect to app
    if (pathname === "/api/auth/google/callback" && method === "GET") {
      const code  = url.searchParams.get("code")  ?? "";
      const error = url.searchParams.get("error") ?? "";
      if (error || !code) return redirect(`${env.APP_BASE_URL}/?auth=error`);
      try {
        const info = await googleExchangeCode(env, code);
        if (!info?.email) return redirect(`${env.APP_BASE_URL}/?auth=error`);
        const dbUser = await upsertUser(env, info);
        if (!dbUser) return redirect(`${env.APP_BASE_URL}/?auth=error`);
        const token = await jwtSign({
          sub:     dbUser.email,
          email:   dbUser.email,
          name:    dbUser.name,
          picture: dbUser.picture,
          tier:    dbUser.tier,
          uid:     dbUser.id,
        }, env.JWT_SECRET);
        return redirect(`${env.APP_BASE_URL}/?token=${token}`);
      } catch (e) {
        console.error("[auth] callback error:", e);
        return redirect(`${env.APP_BASE_URL}/?auth=error`);
      }
    }

    // GET /api/auth/me → current user info (fresh from Turso)
    if (pathname === "/api/auth/me" && method === "GET") {
      const user = await getAuthUser(env, request);
      if (!user) return json({ error: "Not authenticated" }, 401);
      const dbUser = await getUserByEmail(env, user.email as string);
      if (!dbUser) return json(user);
      return json({
        email:       dbUser.email,
        name:        dbUser.name,
        picture:     dbUser.picture,
        tier:        dbUser.tier,
        tasks_today: dbUser.tasks_today ?? 0,
      });
    }

    // POST /api/auth/logout → no-op (client discards JWT)
    if (pathname === "/api/auth/logout" && method === "POST") {
      return json({ ok: true });
    }

    // ═════════════════════════════════════════════════════════════════════
    // PAYMENT ROUTES
    // ═════════════════════════════════════════════════════════════════════

    // POST /api/payments/checkout → create Stripe Checkout session
    if (pathname === "/api/payments/checkout" && method === "POST") {
      const user = await getAuthUser(env, request);
      const err  = requireUser(user);
      if (err) return err;
      if (!env.STRIPE_SECRET_KEY || !env.STRIPE_PRICE_ID) {
        return json({ ok: false, error: "Stripe not configured. Use activation code DICTUM-PRO-DEMO for demo Pro access." });
      }
      const result = await stripePost(env, "checkout/sessions", {
        mode:                                   "subscription",
        customer_email:                         user!.email as string,
        "line_items[0][price]":                 env.STRIPE_PRICE_ID,
        "line_items[0][quantity]":              "1",
        success_url:                            `${env.APP_BASE_URL}/?payment=success&session_id={CHECKOUT_SESSION_ID}`,
        cancel_url:                             `${env.APP_BASE_URL}/?payment=cancelled`,
        "metadata[user_id]":                    String(user!.uid ?? ""),
        "metadata[email]":                      user!.email as string,
        "subscription_data[metadata][user_id]": String(user!.uid ?? ""),
        "subscription_data[metadata][email]":   user!.email as string,
      });
      return json({ ok: true, url: result?.url ?? null });
    }

    // GET /api/payments/portal → Stripe billing portal redirect
    if (pathname === "/api/payments/portal" && method === "GET") {
      const tokenParam = url.searchParams.get("token") ?? "";
      let user = await getAuthUser(env, request);
      if (!user && tokenParam) user = await jwtVerify(tokenParam, env.JWT_SECRET);
      if (!user) return json({ error: "Authentication required" }, 401);
      const dbUser = await getUserByEmail(env, user.email as string);
      if (!dbUser?.stripe_customer_id) return json({ error: "No Stripe customer on file" }, 400);
      const result = await stripePost(env, "billing_portal/sessions", {
        customer:   dbUser.stripe_customer_id as string,
        return_url: env.APP_BASE_URL,
      });
      if (!result?.url) return json({ error: "Could not create portal session" }, 503);
      return redirect(result.url);
    }

    // POST /api/payments/webhook → handle Stripe events
    if (pathname === "/api/payments/webhook" && method === "POST") {
      const payload   = await request.text();
      const sigHeader = request.headers.get("stripe-signature") ?? "";
      let event: any;
      if (env.STRIPE_WEBHOOK_SECRET) {
        event = await verifyStripeWebhook(payload, sigHeader, env.STRIPE_WEBHOOK_SECRET);
        if (!event) return json({ error: "Invalid webhook signature" }, 400);
      } else {
        // Dev mode — skip verification
        try { event = JSON.parse(payload); } catch { return json({ error: "Bad JSON" }, 400); }
      }

      const etype = event.type ?? "";
      const data  = event.data?.object ?? {};

      if (["checkout.session.completed", "customer.subscription.created",
           "customer.subscription.updated", "invoice.payment_succeeded"].includes(etype)) {
        let email: string = data.customer_email || data.metadata?.email || "";
        if (!email && data.customer) email = await getEmailFromCustomer(env, data.customer);
        if (email) {
          const customerId = data.customer ?? "";
          const subId      = data.subscription ?? data.id ?? "";
          await setUserTierByEmail(env, email, "pro", customerId, subId);

          // Invalidate KV rate-limit so they immediately get pro (unlimited)
          const today = new Date().toISOString().slice(0, 10);
          await env.DICTUM_KV.delete(`ratelimit:${email}:${today}`).catch(() => {});
        }
      } else if (["customer.subscription.deleted", "customer.subscription.paused"].includes(etype)) {
        const customerId = data.customer ?? "";
        if (customerId) await setUserTierByCustomer(env, customerId, "free");
      }

      return json({ ok: true, type: etype });
    }

    // GET /api/payments/status → subscription status
    if (pathname === "/api/payments/status" && method === "GET") {
      const user = await getAuthUser(env, request);
      const err  = requireUser(user);
      if (err) return err;
      const dbUser = await getUserByEmail(env, user!.email as string);
      if (!dbUser) return json({ tier: "free", tasks_today: 0, tasks_limit: 3.0, tasks_remaining: 3.0 });
      const limit     = dbUser.tier === "pro" ? -1 : FREE_DAILY_CREDITS;
      const todayUsed = parseFloat(String(dbUser.tasks_today ?? 0));
      return json({
        tier:            dbUser.tier,
        tasks_today:     todayUsed,
        tasks_limit:     limit,
        tasks_remaining: limit === -1 ? -1 : Math.max(0, Math.round((limit - todayUsed) * 10) / 10),
      });
    }

    // ═════════════════════════════════════════════════════════════════════
    // RATE-LIMIT CHECK ENDPOINT (called by Fly.io backend before /api/generate)
    // The Fly backend hits this before spending AI tokens, so the limit
    // is enforced even though compute lives on Fly.
    // ═════════════════════════════════════════════════════════════════════

    // POST /api/auth/check-limit
    if (pathname === "/api/auth/check-limit" && method === "POST") {
      const user = await getAuthUser(env, request);
      if (!user) return json({ allowed: true }); // unauthenticated = BYOK path, no enforcement
      const tier     = (user.tier as string) ?? "free";
      const taskType = request.headers.get("X-Task-Type") ?? "task";
      const result   = await checkAndIncrementTask(env, user.email as string, tier, taskType);
      if (!result.allowed) {
        return json({
          allowed:   false,
          used:      result.used,
          limit:     result.limit,
          tier,
          message:   `Free tier has ${FREE_DAILY_CREDITS} task-credits/day. You've used ${result.used}/${result.limit}. Upgrade to Pro for unlimited builds.`,
        }, 429);
      }
      return json({ allowed: true, used: result.used, limit: result.limit, tier });
    }

    // ═════════════════════════════════════════════════════════════════════
    // PROXY — all other /api/* routes forward to Fly.io backend
    // ═════════════════════════════════════════════════════════════════════

    if (pathname.startsWith("/api/")) {
      const target  = `${env.FLY_BACKEND_URL}${pathname}${url.search}`;
      const headers = new Headers(request.headers);
      headers.set("X-Forwarded-Host", url.hostname);
      // Forward the JWT so Fly backend can still read user context if needed
      return fetch(target, {
        method:  request.method,
        headers,
        body:    ["GET", "HEAD"].includes(request.method) ? undefined : request.body,
      });
    }

    return json({ error: "Not found" }, 404);
  },
};
