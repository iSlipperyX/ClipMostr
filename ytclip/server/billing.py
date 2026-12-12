"""Buying credits with Stripe Checkout.

    POST /api/billing/checkout {"pack": "creator"}  ->  {"url": "https://checkout.stripe.com/..."}

The person pays on Stripe's own page (cards, wallets and whatever else is turned on in the Stripe Dashboard:
no payment method types are fixed here). Credits are added only by the webhook, never by the page Stripe sends
them back to: someone can pay and close the tab before it loads.

    POST /api/stripe/webhook   (set it up in the Dashboard: Developers → Webhooks, with these events)
        checkout.session.completed               paid now (cards): credits added
        checkout.session.async_payment_succeeded paid later (bank debits): credits added then
        checkout.session.async_payment_failed    marked failed
        checkout.session.expired                 marked expired
        charge.refunded                          the refunded share of the credits taken back

Every event's signature is checked with STRIPE_WEBHOOK_SECRET before anything is read, and each event id is
handled once (Stripe retries). A payment adds the credits recorded when its Checkout Session was made, after
checking Stripe charged the amount it was made for.

Keys: STRIPE_SECRET_KEY is best a restricted key (rk_live_...) with write access to Checkout Sessions only.
"""

from __future__ import annotations

import time

from .config import ServerConfig
from .store import Store

API_VERSION = "2026-11-18.endive"
INTEGRATION = "clipmonster_credits_qhxtmvrb"  # tags these sessions in the Dashboard
FULFIL = ("checkout.session.completed", "checkout.session.async_payment_succeeded")


class BillingError(RuntimeError):
    pass


def client(cfg: ServerConfig):
    try:
        import stripe
    except ImportError as exc:
        raise BillingError("Payments need the stripe package: pip install \"ytclip[server]\".") from exc
    if not cfg.payments_on():
        raise BillingError("Payments aren't set up on this server yet.")
    return stripe.StripeClient(cfg.stripe_secret_key, stripe_version=API_VERSION, max_network_retries=2)


def checkout(cfg: ServerConfig, store: Store, user: dict, pack_id: str, base_url: str, *, stripe_client=None) -> str:
    """A Checkout Session for one credit pack; returns the address to send the person to."""
    pack = cfg.pack(pack_id)
    if pack is None:
        raise BillingError("There's no such credit pack.")
    sc = stripe_client or client(cfg)
    amount = int(round(pack.usd * 100))
    params = {
        "mode": "payment",
        "line_items": [{"quantity": 1, "price_data": {
            "currency": cfg.currency, "unit_amount": amount,
            "product_data": {"name": f"{cfg.site_name}: {pack.credits:,} credits",
                             "description": f"{pack.label or 'Credit pack'} for making videos"}}}],
        "client_reference_id": user["id"],
        "metadata": {"user_id": user["id"], "pack": pack.id, "credits": str(pack.credits)},
        "payment_intent_data": {"metadata": {"user_id": user["id"], "pack": pack.id}},
        "success_url": f"{base_url}/#/credits?paid={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{base_url}/#/credits?cancelled=1",
        "integration_identifier": INTEGRATION,
    }
    if user.get("stripe_customer"):
        params["customer"] = user["stripe_customer"]
    else:
        params["customer_email"] = user["email"]
        params["customer_creation"] = "always"
    try:
        session = sc.v1.checkout.sessions.create(params=params, options={
            "idempotency_key": f"checkout-{user['id']}-{pack.id}-{int(time.time() // 30)}"})
    except Exception as exc:  # noqa: BLE001 - stripe.StripeError and network errors alike
        raise BillingError(f"Stripe couldn't start the payment: {getattr(exc, 'user_message', None) or exc}") from exc
    with store.tx() as db:
        db.execute("INSERT OR IGNORE INTO payments (session_id, user_id, pack, credits, amount, currency, status, "
                   "created) VALUES (?, ?, ?, ?, ?, ?, 'open', ?)",
                   (session.id, user["id"], pack.id, pack.credits, amount, cfg.currency, time.time()))
    return session.url


def handle_webhook(cfg: ServerConfig, store: Store, payload: bytes, signature: str, *, stripe_client=None,
                   log=print) -> str:
    """Check and handle one webhook event; returns what was done. Raises BillingError for a bad signature."""
    sc = stripe_client or client(cfg)
    try:
        event = sc.construct_event(payload, signature, cfg.stripe_webhook_secret)
    except Exception as exc:  # noqa: BLE001 - SignatureVerificationError, bad JSON
        raise BillingError(f"The webhook's signature didn't check out: {exc}") from exc
    eid, etype = event.id, event.type
    obj = event.data.object
    with store.tx() as db:
        if db.execute("SELECT 1 FROM stripe_events WHERE id = ?", (eid,)).fetchone():
            return "already handled"
        db.execute("INSERT INTO stripe_events VALUES (?, ?, ?)", (eid, etype, time.time()))
        if etype in FULFIL:
            return _fulfil(store, db, obj, log)
        if etype == "checkout.session.async_payment_failed":
            db.execute("UPDATE payments SET status = 'failed' WHERE session_id = ? AND status = 'open'", (obj.id,))
            return "payment failed"
        if etype == "checkout.session.expired":
            db.execute("UPDATE payments SET status = 'expired' WHERE session_id = ? AND status = 'open'", (obj.id,))
            return "expired"
        if etype == "charge.refunded":
            return _refund(store, db, obj, log)
    return f"ignored {etype}"


def _get(obj, key, default=None):
    try:
        value = obj[key]
    except (KeyError, TypeError, AttributeError):
        value = getattr(obj, key, default)
    return default if value is None else value


def _fulfil(store: Store, db, session, log) -> str:
    sid = _get(session, "id", "")
    if _get(session, "payment_status", "unpaid") == "unpaid":
        return "not paid yet"
    row = db.execute("SELECT * FROM payments WHERE session_id = ?", (sid,)).fetchone()
    if row is None:
        log(f"[billing] a paid Checkout Session this server didn't make: {sid}")
        return "unknown session"
    if row["status"] == "paid":
        return "already paid"
    paid = int(_get(session, "amount_total", 0) or 0)
    if paid < int(row["amount"]):
        log(f"[billing] {sid} paid {paid}, expected {row['amount']}: not credited")
        db.execute("UPDATE payments SET status = 'failed' WHERE session_id = ?", (sid,))
        return "amount mismatch"
    db.execute("UPDATE payments SET status = 'paid', paid = ? WHERE session_id = ?", (time.time(), sid))
    store.add_credits(row["user_id"], int(row["credits"]), "purchase", note=f"{row['pack']} pack ({sid})", db=db)
    customer = _get(session, "customer", "")
    pi = _get(session, "payment_intent", "")
    if customer:
        db.execute("UPDATE users SET stripe_customer = ? WHERE id = ? AND stripe_customer = ''",
                   (str(customer), row["user_id"]))
    if pi:
        db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"pi:{pi}", sid))
    log(f"[billing] {row['credits']} credits for {row['user_id']} ({sid})")
    return "credited"


def _refund(store: Store, db, charge, log) -> str:
    pi = str(_get(charge, "payment_intent", "") or "")
    found = db.execute("SELECT value FROM meta WHERE key = ?", (f"pi:{pi}",)).fetchone() if pi else None
    if not found:
        return "refund for an unknown payment"
    row = db.execute("SELECT * FROM payments WHERE session_id = ?", (found[0],)).fetchone()
    if row is None or row["amount"] <= 0:
        return "refund for an unknown payment"
    refunded = int(_get(charge, "amount_refunded", 0) or 0)
    already = db.execute("SELECT value FROM meta WHERE key = ?", (f"refunded:{row['session_id']}",)).fetchone()
    before = int(already[0]) if already else 0
    share = min(1.0, refunded / row["amount"])
    take = int(round(row["credits"] * share)) - before
    if take <= 0:
        return "nothing more to take back"
    store.add_credits(row["user_id"], -take, "refund", note=f"payment refunded ({row['session_id']})", db=db,
                      allow_negative=True)
    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"refunded:{row['session_id']}", str(before + take)))
    log(f"[billing] took back {take} credits from {row['user_id']} (refund)")
    return "credits taken back"
