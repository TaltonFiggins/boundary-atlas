"""API keys for the $25/yr plan, plus the Stripe webhook that issues and revokes them.

Flow: Stripe Payment Link / Checkout (annual $25 price, success_url=<site>/welcome?session_id={CHECKOUT_SESSION_ID})
  -> checkout.session.completed webhook -> key issued, held in raw_key_pending
  -> buyer lands on /welcome, sees the key once (then only its hash remains)
  -> invoice.paid (renewal) extends expiry; customer.subscription.deleted revokes.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from datetime import UTC, datetime, timedelta

from election_atlas.db import now

KEY_PREFIX = "ea_live_"
GRACE_DAYS = 7


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _expiry(days: int) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).replace(microsecond=0).isoformat()


def issue_key(conn: sqlite3.Connection, *, email: str | None, days: int | None = 365 + GRACE_DAYS,
              plan: str = "annual", stripe_customer_id: str | None = None,
              stripe_subscription_id: str | None = None, checkout_session_id: str | None = None,
              hold_for_reveal: bool = False) -> str:
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    conn.execute(
        """INSERT INTO api_keys (key_hash, key_prefix, email, plan, created_at, expires_at, stripe_customer_id,
                                 stripe_subscription_id, checkout_session_id, raw_key_pending)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (_hash(raw), raw[:14], email, plan, now(), _expiry(days) if days else None, stripe_customer_id,
         stripe_subscription_id, checkout_session_id, raw if hold_for_reveal else None),
    )
    conn.commit()
    return raw


def check_key(conn: sqlite3.Connection, raw: str) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM api_keys WHERE key_hash=?", (_hash(raw),)).fetchone()
    if not row or row["status"] != "active":
        return None
    if row["expires_at"] and row["expires_at"] < now():
        return None
    conn.execute("UPDATE api_keys SET last_used_at=?, request_count=request_count+1 WHERE key_hash=?",
                 (now(), row["key_hash"]))
    conn.commit()
    return row


def reveal_key(conn: sqlite3.Connection, checkout_session_id: str) -> str | None:
    """Return the raw key for a just-completed checkout, exactly once."""
    row = conn.execute("SELECT key_hash, raw_key_pending FROM api_keys WHERE checkout_session_id=?",
                       (checkout_session_id,)).fetchone()
    if not row or not row["raw_key_pending"]:
        return None
    conn.execute("UPDATE api_keys SET raw_key_pending=NULL WHERE key_hash=?", (row["key_hash"],))
    conn.commit()
    return row["raw_key_pending"]


def verify_stripe_signature(payload: bytes, header: str, secret: str, tolerance: int = 300) -> bool:
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    sigs = [p.split("=", 1)[1] for p in header.split(",") if p.startswith("v1=")]
    ts = parts.get("t")
    if not ts or not sigs or abs(time.time() - int(ts)) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, s) for s in sigs)


def handle_stripe_event(conn: sqlite3.Connection, event: dict) -> str:
    kind, obj = event["type"], event["data"]["object"]
    if kind == "checkout.session.completed":
        if conn.execute("SELECT 1 FROM api_keys WHERE checkout_session_id=?", (obj["id"],)).fetchone():
            return "duplicate"
        email = (obj.get("customer_details") or {}).get("email") or obj.get("customer_email")
        issue_key(conn, email=email, stripe_customer_id=obj.get("customer"),
                  stripe_subscription_id=obj.get("subscription"), checkout_session_id=obj["id"],
                  hold_for_reveal=True)
        return "issued"
    if kind == "invoice.paid":
        sub = obj.get("subscription") or (((obj.get("parent") or {}).get("subscription_details")) or {}).get("subscription")
        if sub:
            conn.execute("UPDATE api_keys SET expires_at=?, status='active' WHERE stripe_subscription_id=?",
                         (_expiry(365 + GRACE_DAYS), sub))
            conn.commit()
        return "extended"
    if kind == "customer.subscription.deleted":
        conn.execute("UPDATE api_keys SET status='revoked' WHERE stripe_subscription_id=?", (obj["id"],))
        conn.commit()
        return "revoked"
    return "ignored"


if __name__ == "__main__":  # `uv run python -m election_atlas.billing issue you@example.com`
    import argparse

    from election_atlas.db import connect

    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("issue", help="Issue a key by hand (comp accounts, testing)")
    i.add_argument("email")
    i.add_argument("--days", type=int, default=365 + GRACE_DAYS)
    i.add_argument("--plan", default="comp")
    r = sub.add_parser("revoke")
    r.add_argument("prefix", help="Key prefix as shown in `list`")
    sub.add_parser("list")
    a = p.parse_args()
    c = connect()
    if a.cmd == "issue":
        print(issue_key(c, email=a.email, days=a.days, plan=a.plan))
    elif a.cmd == "revoke":
        n = c.execute("UPDATE api_keys SET status='revoked' WHERE key_prefix=?", (a.prefix,)).rowcount
        c.commit()
        print(f"revoked {n}")
    else:
        for row in c.execute("SELECT key_prefix, email, plan, status, expires_at, request_count, last_used_at FROM api_keys"):
            print(json.dumps(dict(row)))
