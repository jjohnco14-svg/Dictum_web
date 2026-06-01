"""
auth.py — JWT + Google OAuth for Dictum Web (Fly.io backend)
Version: 2.0 — user-scoped, CF Worker aware

Changes from v1:
  - check_and_increment_task now defers to the CF Worker at CF_WORKER_URL/api/auth/check-limit
    so rate limits are always enforced by Cloudflare KV even when the Fly VM wakes from sleep.
  - workspace saved-program counts are scoped per user (WHERE email = ?) instead of global.
  - JWT payload unchanged — fully compatible with existing frontend.
  - Falls back to local SQLite enforcement if CF_WORKER_URL is not set (local dev).

Env vars:
  GOOGLE_CLIENT_ID       — OAuth2 client ID
  GOOGLE_CLIENT_SECRET   — OAuth2 client secret
  JWT_SECRET             — random 32-byte hex string
  APP_BASE_URL           — https://dictum-lang.dev (no trailing slash)
  CF_WORKER_URL          — https://dictum-auth.YOUR_SUBDOMAIN.workers.dev
                           (set this so Fly defers rate-limiting to Cloudflare)
"""
import os, time, json, hashlib, hmac, base64, sqlite3
from typing import Optional
import urllib.request, urllib.parse

# ── Config ────────────────────────────────────────────────────────────────────
GOOGLE_CLIENT_ID     = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
JWT_SECRET           = os.environ.get("JWT_SECRET", "change-me-in-production-32bytes!")
APP_BASE_URL         = os.environ.get("APP_BASE_URL", "http://localhost:8080")
CF_WORKER_URL        = os.environ.get("CF_WORKER_URL", "")   # optional; enables CF rate-limit delegation
GOOGLE_REDIRECT_URI  = f"{APP_BASE_URL}/api/auth/google/callback"

# ── Minimal JWT (HS256, no external deps) ─────────────────────────────────────
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

def _b64url_decode(s: str) -> bytes:
    pad = 4 - len(s) % 4
    return base64.urlsafe_b64decode(s + "=" * (pad % 4))

def jwt_encode(payload: dict, expires_in: int = 86400 * 30) -> str:
    """Sign a JWT with HS256. Default 30-day expiry."""
    header  = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = dict(payload, exp=int(time.time()) + expires_in, iat=int(time.time()))
    body    = _b64url(json.dumps(payload).encode())
    sig     = hmac.new(JWT_SECRET.encode(), f"{header}.{body}".encode(), hashlib.sha256).digest()
    return f"{header}.{body}.{_b64url(sig)}"

def jwt_decode(token: str) -> Optional[dict]:
    """Verify and decode a JWT. Returns None if invalid or expired."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        header, body, sig = parts
        expected = _b64url(
            hmac.new(JWT_SECRET.encode(), f"{header}.{body}".encode(), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(_b64url_decode(body))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None

# ── Google OAuth helpers ───────────────────────────────────────────────────────
def google_auth_url(state: str = "") -> str:
    params = {
        "client_id":     GOOGLE_CLIENT_ID,
        "redirect_uri":  GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope":         "openid email profile",
        "state":         state,
        "access_type":   "online",
    }
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)

def google_exchange_code(code: str) -> Optional[dict]:
    """Exchange auth code for user info. Returns {email, name, picture, sub} or None."""
    try:
        data = urllib.parse.urlencode({
            "code":          code,
            "client_id":     GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri":  GOOGLE_REDIRECT_URI,
            "grant_type":    "authorization_code",
        }).encode()
        req  = urllib.request.Request(
            "https://oauth2.googleapis.com/token", data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"}
        )
        resp     = json.loads(urllib.request.urlopen(req, timeout=10).read())
        id_token = resp.get("id_token", "")
        if not id_token:
            return None
        payload = json.loads(_b64url_decode(id_token.split(".")[1]))
        return {
            "email":   payload.get("email",   ""),
            "name":    payload.get("name",    ""),
            "picture": payload.get("picture", ""),
            "sub":     payload.get("sub",     ""),
        }
    except Exception as e:
        print(f"[auth] google_exchange_code error: {e}")
        return None

# ── User DB helpers ────────────────────────────────────────────────────────────
def init_user_table(conn: sqlite3.Connection):
    conn.execute("""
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
        )""")
    conn.commit()

def upsert_user(conn: sqlite3.Connection, info: dict) -> dict:
    """Create or update a user from Google profile. Returns user row as dict."""
    conn.execute("""
        INSERT INTO users (email, name, picture, google_sub)
        VALUES (:email, :name, :picture, :sub)
        ON CONFLICT(email) DO UPDATE SET
            name       = excluded.name,
            picture    = excluded.picture,
            google_sub = excluded.google_sub,
            last_seen  = datetime('now')
    """, info)
    conn.commit()
    row  = conn.execute(
        "SELECT id, email, name, picture, tier, tasks_today, tasks_reset FROM users WHERE email=?",
        (info["email"],)
    ).fetchone()
    cols = ["id", "email", "name", "picture", "tier", "tasks_today", "tasks_reset"]
    return dict(zip(cols, row))

def get_user_by_email(conn: sqlite3.Connection, email: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT id, email, name, picture, tier, tasks_today, tasks_reset FROM users WHERE email=?",
        (email,)
    ).fetchone()
    if not row:
        return None
    return dict(zip(["id", "email", "name", "picture", "tier", "tasks_today", "tasks_reset"], row))

# ── Workspace program count — USER-SCOPED (bug fix from v1) ───────────────────
def count_user_programs(conn: sqlite3.Connection, email: str) -> int:
    """Returns how many programs the given user has saved. User-scoped, not global."""
    row = conn.execute(
        "SELECT COUNT(*) FROM programs WHERE owner_email = ?", (email,)
    ).fetchone()
    return int(row[0]) if row else 0

# ── Rate limiting ──────────────────────────────────────────────────────────────
FREE_DAILY_CREDITS = 3.0
TASK_COST          = {"task": 1.0, "refine": 0.5}

def check_and_increment_task(
    conn: sqlite3.Connection,
    email: str,
    tier: str,
    cost: float = 1.0,
    bearer_token: str = "",
    task_type: str = "task",
) -> tuple[bool, float, float]:
    """
    Enforce per-user daily task-credit limit.

    If CF_WORKER_URL is set, delegates to the Cloudflare Worker at
    POST /api/auth/check-limit so KV is the source of truth and the
    limit holds even when the Fly VM was sleeping.

    Falls back to local SQLite if CF_WORKER_URL is unset (local dev).

    Returns: (allowed, used, limit)
    """
    if tier == "pro":
        return True, 0.0, -1.0

    # ── CF Worker delegation (production path) ────────────────────────────────
    if CF_WORKER_URL and bearer_token:
        try:
            req = urllib.request.Request(
                f"{CF_WORKER_URL}/api/auth/check-limit",
                data=b"{}",
                method="POST",
                headers={
                    "Authorization":  f"Bearer {bearer_token}",
                    "Content-Type":   "application/json",
                    "X-Task-Type":    task_type,
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                result = json.loads(resp.read())
                return (
                    bool(result.get("allowed", True)),
                    float(result.get("used",   0.0)),
                    float(result.get("limit",  FREE_DAILY_CREDITS)),
                )
        except urllib.error.HTTPError as e:
            if e.code == 429:
                body = json.loads(e.read())
                return False, float(body.get("used", 0)), FREE_DAILY_CREDITS
            # Network error — fall through to local enforcement
            print(f"[auth] CF rate-limit check failed ({e}), falling back to local SQLite")
        except Exception as ex:
            print(f"[auth] CF rate-limit check error ({ex}), falling back to local SQLite")

    # ── Local SQLite fallback (dev / CF unreachable) ──────────────────────────
    # Reset counter if new day
    conn.execute("""
        UPDATE users SET tasks_today=0, tasks_reset=date('now')
        WHERE email=? AND tasks_reset < date('now')
    """, (email,))
    conn.commit()

    row  = conn.execute("SELECT tasks_today FROM users WHERE email=?", (email,)).fetchone()
    used = float(row[0]) if row else 0.0

    if used + cost > FREE_DAILY_CREDITS:
        return False, used, FREE_DAILY_CREDITS

    conn.execute("UPDATE users SET tasks_today=tasks_today+? WHERE email=?", (cost, email))
    conn.commit()
    return True, round(used + cost, 1), FREE_DAILY_CREDITS

# Backward compat alias
check_and_increment_chat = check_and_increment_task
