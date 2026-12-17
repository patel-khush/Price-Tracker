"""notifier.py - sends price-drop push notifications through Firebase Cloud Messaging (HTTP v1).

Flow:
  1. Find every watch (users/{uid}/watches/{product_id}) for the product that has alerts on
     and whose target price (if any) has been reached.
  2. Load each of those users' fcm_token from users/{uid}.
  3. Send with messaging.send_each_for_multicast (500 tokens per batch), high priority,
     with BOTH a notification payload and a data payload.
  4. Delete fcm_token fields that FCM reports as unregistered / invalid.

Firestore note: the collection-group query on watches.product_id needs a collection-group
single-field index (Firebase console > Firestore > Indexes > Single field > watches > product_id
> enable "Collection group" scope). Without it Firestore returns FailedPrecondition with a
link that creates the index.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

import firebase_admin
from firebase_admin import credentials, firestore, messaging
from google.cloud import firestore as gcf
from google.cloud.firestore_v1.base_query import FieldFilter

log = logging.getLogger("pricetracker.notifier")

FCM_BATCH_SIZE = 500  # hard limit of send_each_for_multicast
CURRENCY_SYMBOLS = {"INR": "\u20b9", "USD": "$", "EUR": "\u20ac", "GBP": "\u00a3"}


def ensure_firebase_app() -> firebase_admin.App:
    """Initialize the default Firebase app once (safe to call many times)."""
    try:
        return firebase_admin.get_app()
    except ValueError:
        pass
    cred_json = os.getenv("FIREBASE_CREDENTIALS_JSON")
    cred_path = os.getenv("FIREBASE_CREDENTIALS") or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if cred_json:
        cred = credentials.Certificate(json.loads(cred_json))
    elif cred_path:
        cred = credentials.Certificate(cred_path)
    else:
        cred = credentials.ApplicationDefault()
    return firebase_admin.initialize_app(cred)


def _money(currency: str, amount: float) -> str:
    symbol = CURRENCY_SYMBOLS.get((currency or "").upper())
    if symbol:
        return f"{symbol}{amount:,.2f}"
    return f"{amount:,.2f} {currency}".strip()


def _collect_recipients(db: Any, product_id: str, new_price: float) -> dict[str, Any]:
    """Return {fcm_token: user_document_reference} for users who should be alerted."""
    watch_query = db.collection_group("watches").where(
        filter=FieldFilter("product_id", "==", product_id)
    )
    user_refs = []
    seen_uids: set[str] = set()
    for watch in watch_query.stream():
        data = watch.to_dict() or {}
        if not data.get("alert_enabled", False):
            continue
        target = data.get("target_price")
        if target is not None and new_price > float(target):
            continue  # price has not reached this user's target yet
        user_ref = watch.reference.parent.parent  # users/{uid}
        if user_ref is None or user_ref.id in seen_uids:
            continue
        seen_uids.add(user_ref.id)
        user_refs.append(user_ref)

    recipients: dict[str, Any] = {}
    if not user_refs:
        return recipients
    for snapshot in db.get_all(user_refs):
        if not snapshot.exists:
            continue
        token = (snapshot.to_dict() or {}).get("fcm_token")
        if token and isinstance(token, str):
            recipients[token] = snapshot.reference
    return recipients


def _send_price_drop_sync(
    product_id: str,
    title: str,
    canonical_url: str,
    old_price: float,
    new_price: float,
    currency: str,
) -> dict[str, int]:
    ensure_firebase_app()
    db = firestore.client()

    stats = {"recipients": 0, "sent": 0, "failed": 0, "tokens_deleted": 0}
    if old_price <= 0 or new_price >= old_price:
        return stats
    drop_percent = (old_price - new_price) / old_price * 100.0

    recipients = _collect_recipients(db, product_id, new_price)
    stats["recipients"] = len(recipients)
    if not recipients:
        return stats

    short_title = (title or "Tracked product").strip()
    if len(short_title) > 80:
        short_title = short_title[:77] + "..."

    
    # FCM data values MUST be strings.
   # FCM data values MUST be strings. Data-only payload ensures onMessageReceived()
    # always runs on Android (even in background) so the "Buy Now" action button renders.
    data = {
        "product_id": product_id,
        "title": short_title,
        "image_url": "",
        "url": canonical_url,
        "old_price": f"{old_price:.2f}",
        "new_price": f"{new_price:.2f}",
        "drop_percent": f"{drop_percent:.2f}",
        "currency": (currency or "INR").upper(),
    }
    android = messaging.AndroidConfig(priority="high")

    tokens = list(recipients.keys())
    for start in range(0, len(tokens), FCM_BATCH_SIZE):
        batch = tokens[start:start + FCM_BATCH_SIZE]
        message = messaging.MulticastMessage(
            tokens=batch, data=data, android=android
        )
        try:
            response = messaging.send_each_for_multicast(message)
        except Exception:
            log.exception("FCM multicast failed for product %s", product_id)
            stats["failed"] += len(batch)
            continue

        for token, result in zip(batch, response.responses):
            if result.success:
                stats["sent"] += 1
                continue
            stats["failed"] += 1
            exc = result.exception
            if isinstance(exc, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
                user_ref = recipients[token]
                try:
                    current = (user_ref.get().to_dict() or {}).get("fcm_token")
                    if current == token:  # do not delete a token the app refreshed meanwhile
                        user_ref.update({"fcm_token": gcf.DELETE_FIELD})
                        stats["tokens_deleted"] += 1
                except Exception:
                    log.exception("Could not delete stale fcm_token for %s", user_ref.id)
            else:
                log.warning("FCM send failed for one token: %r", exc)

    log.info("Price-drop notify product=%s %s", product_id, stats)
    return stats


async def notify_price_drop(
    product_id: str,
    title: str,
    canonical_url: str,
    old_price: float,
    new_price: float,
    currency: str,
) -> dict[str, int]:
    """Async wrapper: firebase_admin is blocking, so it runs in a worker thread."""
    return await asyncio.to_thread(
        _send_price_drop_sync, product_id, title, canonical_url, old_price, new_price, currency
    )