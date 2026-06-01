"""
payments.py — Stripe integration for Dictum Pro (Fly.io backend)
Version: 2.0 — user-scoped tier updates

Changes from v1:
  - handle_webhook_event now also clears the user's KV rate-limit key via
    CF_WORKER_URL so Pro access is instant without waiting for midnight reset.
  - No other functional changes — Stripe flow is identical.

Env vars:
  STRIPE_SECRET_KEY       — sk_live_... or sk_test_...
  STRIPE_WEBHOOK_SECRET   — whsec_... (from Stripe Dashboard)
  STRIPE_PRICE_ID         — price_... (monthly Pro plan)
  APP_BASE_URL            — https://dictum-lang.dev
  CF_WORKER_URL           — https://dictum-auth.YOUR_SUBDOMAIN.workers.dev
                            If set, the webhook also notifies CF to clear KV.
"""
import os, json, hmac, hashlib, time
import urllib.request, urllib.parse
from typing import Optional

STRIPE_SECRET_KEY     = os.environ.get("STRIPE_SECRET_KEY",     "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_ID       = os.environ.get("STRIPE_PRICE_ID",       "")
APP_BASE_URL          = os.environ.get("APP_BASE_URL",          "http://localhost:8080")
CF_WORKER_URL         = os.environ.get("CF_WORKER_URL",         "")

# ── Stripe API helpers ─────────────────────────────────────────────────────────
def _stripe_post(path: str, data: dict) -> Optional[dict]:
    """POST to Stripe API with form-encoded data."""
    if not STRIPE_SECRET_KEY:
        return None
    body = urllib.parse.urlencode(data).encode()
    req  = urllib.request.Request(
        f"https://api.stripe.com/v1/{path}",
        data=body,
        headers={
            "Authorization": f"Bearer {STRIPE_SECRET_KEY}",
            "Content-Type":  "application/x-www-form-urlencoded",
        },
    )
    try:
        return json.loads(urllib.request.urlopen(req, timeout=15).read())
    except Exception as e:
        print(f"[stripe] {path} error: {e}")
        return None

def _stripe_get(path: str) -> Optional[dict]:
    if not STRIPE_SECRET_KEY:
        return None
    req = urllib.request.Request(
        f"https://api.stripe.com/v1/{path}",
        headers={"Authorization": f"Bearer {STRIPE_SECRET_KEY}"},
    )
    try:
        return json.loads(urllib.request.urlopen(req, timeout=15).read())
    except Exception as e:
        print(f"[stripe] GET {path} error: {e}")
        return None

# ── Checkout session ───────────────────────────────────────────────────────────
def create_checkout_session(email: str, user_id: int) -> Optional[str]:
    """Create a Stripe Checkout Session for the Pro monthly plan. Returns URL or None."""
    if not STRIPE_SECRET_KEY or not STRIPE_PRICE_ID:
        return None
    result = _stripe_post("checkout/sessions", {
        "mode":                                   "subscription",
        "customer_email":                         email,
        "line_items[0][price]":                   STRIPE_PRICE_ID,
        "line_items[0][quantity]":                "1",
        "success_url":                            f"{APP_BASE_URL}/?payment=success&session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url":                             f"{APP_BASE_URL}/?payment=cancelled",
        "metadata[user_id]":                      str(user_id),
        "metadata[email]":                        email,
        "subscription_data[metadata][user_id]":   str(user_id),
        "subscription_data[metadata][email]":     email,
    })
    return result.get("url") if result else None

# ── Billing portal ─────────────────────────────────────────────────────────────
def create_portal_session(stripe_customer_id: str) -> Optional[str]:
    """Returns Stripe billing portal URL so users can manage/cancel their subscription."""
    result = _stripe_post("billing_portal/sessions", {
        "customer":   stripe_customer_id,
        "return_url": APP_BASE_URL,
    })
    return result.get("url") if result else None

# ── Webhook verification ───────────────────────────────────────────────────────
def verify_webhook(payload: bytes, sig_header: str) -> Optional[dict]:
    """Verify Stripe webhook signature. Returns event dict or None."""
    if not STRIPE_WEBHOOK_SECRET:
        # Dev mode — skip verification
        try:
            return json.loads(payload)
        except Exception:
            return None
    try:
        parts     = {p.split("=")[0]: p.split("=")[1] for p in sig_header.split(",")}
        timestamp = parts.get("t", "0")
        v1_sig    = parts.get("v1", "")
        signed    = f"{timestamp}.".encode() + payload
        expected  = hmac.new(STRIPE_WEBHOOK_SECRET.encode(), signed, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, v1_sig):
            return None
        if abs(time.time() - int(timestamp)) > 300:
            return None
        return json.loads(payload)
    except Exception as e:
        print(f"[stripe] webhook verify error: {e}")
        return None

# ── Webhook event handler ──────────────────────────────────────────────────────
def handle_webhook_event(event: dict, conn) -> str:
    """
    Process a verified Stripe event. Updates user.tier in SQLite.
    If CF_WORKER_URL is set, also fires the same event to the CF Worker
    so Turso + KV stay in sync (the CF Worker handles its own DB update).
    Returns a status string for logging.
    """
    etype = event.get("type", "")
    data  = event.get("data", {}).get("object", {})

    if etype in ("checkout.session.completed", "customer.subscription.created",
                 "customer.subscription.updated", "invoice.payment_succeeded"):
        email = (
            data.get("customer_email")
            or data.get("metadata", {}).get("email")
            or _get_email_from_customer(data.get("customer", ""))
        )
        if email:
            customer_id  = data.get("customer", "")
            subscription = data.get("subscription") or data.get("id", "")
            conn.execute("""
                UPDATE users SET tier='pro',
                    stripe_customer_id=?, stripe_subscription=?
                WHERE email=?
            """, (customer_id, subscription, email))
            conn.commit()
            _notify_cf_worker(event)
            return f"upgraded {email} to pro"

    elif etype in ("customer.subscription.deleted", "customer.subscription.paused"):
        customer_id = data.get("customer", "")
        conn.execute("""
            UPDATE users SET tier='free', stripe_subscription=NULL
            WHERE stripe_customer_id=?
        """, (customer_id,))
        conn.commit()
        _notify_cf_worker(event)
        return f"downgraded customer {customer_id} to free"

    return f"unhandled event {etype}"

def _get_email_from_customer(customer_id: str) -> str:
    if not customer_id:
        return ""
    data = _stripe_get(f"customers/{customer_id}")
    return data.get("email", "") if data else ""

def _notify_cf_worker(event: dict):
    """
    Forward the Stripe event to the CF Worker's /api/payments/webhook
    so Turso + KV are also updated. Fire-and-forget.
    Only runs if CF_WORKER_URL is configured and STRIPE_WEBHOOK_SECRET is set.
    """
    if not CF_WORKER_URL or not STRIPE_WEBHOOK_SECRET:
        return
    try:
        payload = json.dumps(event).encode()
        # Re-sign with same secret so CF Worker validates it
        timestamp = str(int(time.time()))
        signed    = f"{timestamp}.".encode() + payload
        sig       = hmac.new(STRIPE_WEBHOOK_SECRET.encode(), signed, hashlib.sha256).hexdigest()
        sig_header = f"t={timestamp},v1={sig}"
        req = urllib.request.Request(
            f"{CF_WORKER_URL}/api/payments/webhook",
            data=payload,
            method="POST",
            headers={
                "Content-Type":      "application/json",
                "stripe-signature":  sig_header,
            },
        )
        urllib.request.urlopen(req, timeout=5)
    except Exception as e:
        print(f"[payments] CF Worker notify failed (non-fatal): {e}")
