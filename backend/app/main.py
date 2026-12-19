# backend/app/main.py
from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Optional
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
load_dotenv()

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, status  # noqa: E402
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer  # noqa: E402
from firebase_admin import auth as firebase_auth  # noqa: E402
from firebase_admin import firestore as fb_firestore  # noqa: E402
from google.cloud import firestore as gcf  # noqa: E402
from google.cloud.firestore_v1.base_query import FieldFilter  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from app.normalizer import InvalidProductURL, canonicalize  # noqa: E402
from app.notifier import ensure_firebase_app, notify_price_drop  # noqa: E402
from app.scraper import (  # noqa: E402
    BlockedError,
    DomainPausedError,
    PriceNotFoundError,
    create_session,
    resolve_short_url,
    scrape_product,
)
from app.worker import PriceWorker  # noqa: E402

logger = logging.getLogger("pricetracker.main")

MAX_PRIORITY_WATCHES = 5
PRICE_EPSILON = 0.005


def _configure_app_logging() -> None:
    pt_logger = logging.getLogger("pricetracker")
    pt_logger.setLevel(logging.INFO)
    if not pt_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        pt_logger.addHandler(handler)
    pt_logger.propagate = False


# --------------------------------------------------------------------------- #
# Lifespan
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    _configure_app_logging()
    ensure_firebase_app()
    app.state.db = fb_firestore.client()
    app.state.session = create_session()
    worker = PriceWorker()
    app.state.worker = worker
    await worker.start()
    try:
        yield
    finally:
        try:
            await worker.stop()
        finally:
            session = getattr(app.state, "session", None)
            if session is not None:
                try:
                    closer = getattr(session, "close", None)
                    if closer is not None:
                        result = closer()
                        if asyncio.iscoroutine(result):
                            await result
                except Exception:  # noqa: BLE001
                    logger.exception("Failed to close scraper session")


app = FastAPI(title="Price Tracker API", version="1.1.0", lifespan=lifespan)


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
_bearer = HTTPBearer(auto_error=False)


async def get_current_uid(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> str:
    if creds is None or creds.scheme.lower() != "bearer" or not creds.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        decoded = await asyncio.to_thread(firebase_auth.verify_id_token, creds.credentials)
    except Exception:  # noqa: BLE001
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    uid = decoded.get("uid") or decoded.get("sub")
    if not uid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return str(uid)


api = APIRouter(prefix="/api/v1", dependencies=[Depends(get_current_uid)])


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
class WatchRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    target_price: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    is_priority: bool = False


class ClientSnapshotRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=2048)
    title: str = Field(..., min_length=1, max_length=500)
    price: float = Field(..., gt=0, le=1_000_000_000, allow_inf_nan=False)
    image_url: Optional[str] = Field(default=None, max_length=2048)
    in_stock: bool = True
    target_price: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    currency: str = Field(default="INR", min_length=1, max_length=8)
    is_priority: bool = False


class WatchUpdateRequest(BaseModel):
    target_price: Optional[float] = Field(default=None, ge=0, le=1_000_000_000, allow_inf_nan=False)
    clear_target_price: bool = False
    is_priority: Optional[bool] = None


class WatchResponse(BaseModel):
    product_id: str
    title: str
    image_url: str
    currency: str
    current_price: Optional[float]
    in_stock: bool
    poll_tier: str


class DeviceTokenRequest(BaseModel):
    fcm_token: str = Field(..., min_length=1, max_length=4096)


# --------------------------------------------------------------------------- #
# SSRF / DNS validation
# --------------------------------------------------------------------------- #
def _ip_is_forbidden(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def assert_public_host(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="URL must use http or https")
    host = parts.hostname
    if not host:
        raise HTTPException(status_code=400, detail="URL has no hostname")
    port = parts.port or (443 if parts.scheme == "https" else 80)

    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
    except socket.gaierror:
        raise HTTPException(status_code=400, detail="Hostname could not be resolved")
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Hostname validation failed")

    if not infos:
        raise HTTPException(status_code=400, detail="Hostname could not be resolved")

    for info in infos:
        raw = str(info[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="Hostname resolved to an invalid address")
        if _ip_is_forbidden(ip):
            raise HTTPException(status_code=400, detail="URL resolves to a disallowed address")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _poll_tier(priority_count: int) -> str:
    return "priority" if priority_count > 0 else "standard"


def _same_price(a: Optional[float], b: Optional[float]) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) < PRICE_EPSILON


def _to_float(value: Any) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _sanitize_image_url(raw: Optional[str]) -> str:
    if not raw:
        return ""
    cleaned = raw.strip()
    if urlsplit(cleaned).scheme.lower() in ("http", "https"):
        return cleaned
    return ""


def _is_client_managed(product_data: dict[str, Any]) -> bool:
    domain = str(product_data.get("domain") or "").lower()
    return (
        product_data.get("fetch_mode") == "client"
        or domain == "flipkart.com"
        or domain.endswith(".flipkart.com")
    )


def _count_priority_watches(db: Any, uid: str) -> int:
    docs = (
        db.collection("users")
        .document(uid)
        .collection("watches")
        .where(filter=FieldFilter("is_priority", "==", True))
        .limit(MAX_PRIORITY_WATCHES)
        .get()
    )
    return len(list(docs))


def _record_history(
    transaction: gcf.Transaction,
    product_ref: Any,
    price: Optional[float],
    in_stock: bool,
    source: str,
    now: datetime,
) -> None:
    history_ref = product_ref.collection("price_history").document()
    transaction.set(
        history_ref,
        {
            "price": price,
            "in_stock": bool(in_stock),
            "source": source,
            "recorded_at": now,
        },
    )


def _delete_price_history_if_orphaned(db: Any, product_id: str, batch_size: int = 400) -> int:
    product_ref = db.collection("products").document(product_id)
    if product_ref.get().exists:
        # Guard in case someone re-added the exact same product right after delete
        return 0
    history_col = product_ref.collection("price_history")
    deleted = 0
    while True:
        docs = list(history_col.limit(batch_size).stream())
        if not docs:
            break
        batch = db.batch()
        for doc in docs:
            batch.delete(doc.reference)
        batch.commit()
        deleted += len(docs)
    return deleted


# --------------------------------------------------------------------------- #
# POST /api/v1/watch
# --------------------------------------------------------------------------- #
@api.post("/watch", response_model=WatchResponse)
async def create_watch(
    body: WatchRequest,
    request: Request,
    uid: str = Depends(get_current_uid),
) -> WatchResponse:
    db = request.app.state.db
    worker: PriceWorker = request.app.state.worker
    session = request.app.state.session

    raw_url = body.url.strip()
    await assert_public_host(raw_url)

    try:
        resolved_url = await resolve_short_url(session, raw_url)
    except HTTPException:
        raise
    except DomainPausedError as exc:
        logger.warning("Short-link domain paused for %s: %s", raw_url, exc)
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception:  # noqa: BLE001
        logger.exception("resolve_short_url failed")
        raise HTTPException(status_code=502, detail="Could not resolve the product link")

    try:
        canonical = canonicalize(resolved_url)
    except InvalidProductURL as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Unsupported or invalid product URL")

    await assert_public_host(canonical.canonical_url)

    product_id = canonical.product_id

    # Fail fast on duplicates / priority limit before the expensive scrape.
    watch_ref = db.collection("users").document(uid).collection("watches").document(product_id)
    existing = await asyncio.to_thread(watch_ref.get)
    if existing.exists:
        raise HTTPException(status_code=409, detail="Product is already being watched")
    if body.is_priority:
        count = await asyncio.to_thread(_count_priority_watches, db, uid)
        if count >= MAX_PRIORITY_WATCHES:
            raise HTTPException(
                status_code=409,
                detail=f"Priority limit reached ({MAX_PRIORITY_WATCHES} per user)",
            )

    try:
        scraped = await scrape_product(session, canonical.canonical_url)
    except PriceNotFoundError:
        raise HTTPException(status_code=422, detail="Could not find a price for this product")
    except DomainPausedError as exc:
        logger.warning("Domain paused for %s: %s", canonical.canonical_url, exc)
        raise HTTPException(status_code=503, detail=str(exc))
    except BlockedError as exc:
        logger.warning("BlockedError for %s: %s", canonical.canonical_url, exc)
        raise HTTPException(status_code=503, detail="Store temporarily blocked the request; try again later")
    except Exception:  # noqa: BLE001
        logger.exception("scrape_product failed")
        raise HTTPException(status_code=502, detail="Failed to fetch product details")

    price = round(float(scraped.price), 2) if scraped.price is not None else None
    title = scraped.title or ""
    image_url = scraped.image_url or ""
    currency = scraped.currency or ""
    in_stock = bool(scraped.in_stock)
    is_priority = body.is_priority
    target_price = round(float(body.target_price), 2) if body.target_price is not None else None

    def _run_transaction() -> dict[str, Any]:
        product_ref = db.collection("products").document(product_id)
        w_ref = db.collection("users").document(uid).collection("watches").document(product_id)
        watches_col = db.collection("users").document(uid).collection("watches")

        @gcf.transactional
        def _tx(transaction: gcf.Transaction) -> dict[str, Any]:
            now = _now()

            # ---- reads ----
            watch_snap = w_ref.get(transaction=transaction)
            if watch_snap.exists:
                raise HTTPException(status_code=409, detail="Product is already being watched")

            if is_priority:
                priority_docs = list(
                    watches_col.where(filter=FieldFilter("is_priority", "==", True))
                    .limit(MAX_PRIORITY_WATCHES)
                    .get(transaction=transaction)
                )
                if len(priority_docs) >= MAX_PRIORITY_WATCHES:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Priority limit reached ({MAX_PRIORITY_WATCHES} per user)",
                    )

            product_snap = product_ref.get(transaction=transaction)

            # ---- writes ----
            if product_snap.exists:
                existing_product = product_snap.to_dict() or {}
                old_price = _to_float(existing_product.get("current_price"))
                old_stock = bool(existing_product.get("in_stock", True))

                subscriber_count = int(existing_product.get("subscriber_count") or 0) + 1
                priority_count = int(existing_product.get("priority_count") or 0) + (1 if is_priority else 0)
                updates: dict[str, Any] = {
                    "subscriber_count": subscriber_count,
                    "priority_count": priority_count,
                    "poll_tier": _poll_tier(priority_count),
                }
                price_changed = price is not None and not _same_price(price, old_price)
                stock_changed = in_stock != old_stock
                if price_changed:
                    lowest = _to_float(existing_product.get("lowest_price"))
                    highest = _to_float(existing_product.get("highest_price"))
                    updates["current_price"] = price
                    updates["lowest_price"] = price if lowest is None else min(lowest, price)
                    updates["highest_price"] = price if highest is None else max(highest, price)
                    updates["last_checked_at"] = now
                    updates["last_changed_at"] = now
                if stock_changed:
                    updates["in_stock"] = in_stock
                    updates["last_changed_at"] = now
                transaction.update(product_ref, updates)
                if price_changed or stock_changed:
                    _record_history(
                        transaction,
                        product_ref,
                        price if price is not None else old_price,
                        in_stock,
                        "server",
                        now,
                    )
                product_data = {**existing_product, **updates}
            else:
                priority_count = 1 if is_priority else 0
                product_data = {
                    "product_id": product_id,
                    "canonical_url": canonical.canonical_url,
                    "domain": canonical.domain,
                    "title": title,
                    "image_url": image_url,
                    "currency": currency,
                    "current_price": price,
                    "lowest_price": price,
                    "highest_price": price,
                    "in_stock": in_stock,
                    "subscriber_count": 1,
                    "poll_tier": _poll_tier(priority_count),
                    "priority_count": priority_count,
                    "fetch_mode": "server",
                    "last_checked_at": now,
                    "last_changed_at": now,
                }
                transaction.set(product_ref, product_data)
                _record_history(transaction, product_ref, price, in_stock, "server", now)

            watch_data = {
                "product_id": product_id,
                "canonical_url": canonical.canonical_url,
                "title": product_data.get("title") or title,
                "image_url": product_data.get("image_url") or image_url,
                "currency": product_data.get("currency") or currency,
                "initial_price": price,
                "target_price": target_price,
                "alert_enabled": True,
                "is_priority": is_priority,
                "created_at": now,
            }
            transaction.set(w_ref, watch_data)
            return product_data

        return _tx(db.transaction())

    try:
        product_data = await asyncio.to_thread(_run_transaction)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("Watch transaction failed")
        raise HTTPException(status_code=500, detail="Failed to save watch")

    try:
        worker.add_product(product_id, product_data)
    except Exception:  # noqa: BLE001
        logger.exception("worker.add_product failed for %s", product_id)

    return WatchResponse(
        product_id=product_id,
        title=str(product_data.get("title") or ""),
        image_url=str(product_data.get("image_url") or ""),
        currency=str(product_data.get("currency") or ""),
        current_price=product_data.get("current_price"),
        in_stock=bool(product_data.get("in_stock")),
        poll_tier=str(product_data.get("poll_tier") or "standard"),
    )


# --------------------------------------------------------------------------- #
# POST /api/v1/watch/client-snapshot (on-device Flipkart extraction)
# --------------------------------------------------------------------------- #
@api.post("/watch/client-snapshot", response_model=WatchResponse)
async def save_client_snapshot(
    body: ClientSnapshotRequest,
    request: Request,
    uid: str = Depends(get_current_uid),
) -> WatchResponse:
    db = request.app.state.db

    raw_url = body.url.strip()
    try:
        canonical = canonicalize(raw_url)
    except InvalidProductURL as exc:
        raise HTTPException(status_code=400, detail=str(exc) or "Unsupported or invalid product URL")

    if canonical.domain != "flipkart.com":
        raise HTTPException(status_code=400, detail="Only Flipkart product URLs are accepted here")

    product_id = canonical.product_id
    price = round(float(body.price), 2)
    title = body.title.strip()
    image_url = _sanitize_image_url(body.image_url)
    currency = body.currency.strip().upper() or "INR"
    in_stock = bool(body.in_stock)
    is_priority = body.is_priority
    target_price = round(float(body.target_price), 2) if body.target_price is not None else None

    def _run_transaction() -> tuple[dict[str, Any], Optional[float]]:
        product_ref = db.collection("products").document(product_id)
        w_ref = db.collection("users").document(uid).collection("watches").document(product_id)
        watches_col = db.collection("users").document(uid).collection("watches")

        @gcf.transactional
        def _tx(transaction: gcf.Transaction) -> tuple[dict[str, Any], Optional[float]]:
            now = _now()

            # ---- reads ----
            watch_snap = w_ref.get(transaction=transaction)
            already_watching = watch_snap.exists

            if not already_watching and is_priority:
                priority_docs = list(
                    watches_col.where(filter=FieldFilter("is_priority", "==", True))
                    .limit(MAX_PRIORITY_WATCHES)
                    .get(transaction=transaction)
                )
                if len(priority_docs) >= MAX_PRIORITY_WATCHES:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Priority limit reached ({MAX_PRIORITY_WATCHES} per user)",
                    )

            product_snap = product_ref.get(transaction=transaction)
            old_price: Optional[float] = None

            # ---- writes ----
            if product_snap.exists:
                existing_product = product_snap.to_dict() or {}
                old_price = _to_float(existing_product.get("current_price"))
                old_stock = bool(existing_product.get("in_stock", True))

                subscriber_count = int(existing_product.get("subscriber_count") or 0)
                priority_count = int(existing_product.get("priority_count") or 0)
                if not already_watching:
                    subscriber_count += 1
                    if is_priority:
                        priority_count += 1

                updates: dict[str, Any] = {
                    "subscriber_count": subscriber_count,
                    "priority_count": priority_count,
                    "poll_tier": _poll_tier(priority_count),
                    "fetch_mode": "client",
                    "last_checked_at": now,
                }
                if title and not existing_product.get("title"):
                    updates["title"] = title
                if image_url and not existing_product.get("image_url"):
                    updates["image_url"] = image_url

                price_changed = not _same_price(price, old_price)
                stock_changed = in_stock != old_stock
                if price_changed:
                    lowest = _to_float(existing_product.get("lowest_price"))
                    highest = _to_float(existing_product.get("highest_price"))
                    updates["current_price"] = price
                    updates["lowest_price"] = price if lowest is None else min(lowest, price)
                    updates["highest_price"] = price if highest is None else max(highest, price)
                    updates["last_changed_at"] = now
                if stock_changed:
                    updates["in_stock"] = in_stock
                    updates["last_changed_at"] = now

                transaction.update(product_ref, updates)
                if price_changed or stock_changed:
                    _record_history(transaction, product_ref, price, in_stock, "client", now)
                product_data = {**existing_product, **updates}
            else:
                existing_watch = watch_snap.to_dict() if already_watching else {}
                watch_priority = bool(existing_watch.get("is_priority")) if already_watching else is_priority
                priority_count = 1 if watch_priority else 0
                product_data = {
                    "product_id": product_id,
                    "canonical_url": canonical.canonical_url,
                    "domain": canonical.domain,
                    "title": title,
                    "image_url": image_url,
                    "currency": currency,
                    "current_price": price,
                    "lowest_price": price,
                    "highest_price": price,
                    "in_stock": in_stock,
                    "subscriber_count": 1,
                    "poll_tier": _poll_tier(priority_count),
                    "priority_count": priority_count,
                    "fetch_mode": "client",
                    "last_checked_at": now,
                    "last_changed_at": now,
                }
                transaction.set(product_ref, product_data)
                _record_history(transaction, product_ref, price, in_stock, "client", now)

            if already_watching:
                existing_watch = watch_snap.to_dict() or {}
                watch_updates: dict[str, Any] = {}
                if not existing_watch.get("title") and (product_data.get("title") or title):
                    watch_updates["title"] = product_data.get("title") or title
                if not existing_watch.get("image_url") and (product_data.get("image_url") or image_url):
                    watch_updates["image_url"] = product_data.get("image_url") or image_url
                if watch_updates:
                    transaction.update(w_ref, watch_updates)
            else:
                watch_data = {
                    "product_id": product_id,
                    "canonical_url": canonical.canonical_url,
                    "title": product_data.get("title") or title,
                    "image_url": product_data.get("image_url") or image_url,
                    "currency": product_data.get("currency") or currency,
                    "initial_price": price,
                    "target_price": target_price,
                    "alert_enabled": True,
                    "is_priority": is_priority,
                    "created_at": now,
                }
                transaction.set(w_ref, watch_data)

            return product_data, old_price

        return _tx(db.transaction())

    try:
        product_data, old_price = await asyncio.to_thread(_run_transaction)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("Client snapshot transaction failed")
        raise HTTPException(status_code=500, detail="Failed to save watch")

    if old_price is not None and price < old_price:
        logger.info(
            "Flipkart price drop detected for %s: %s -> %s",
            product_id[:8],
            old_price,
            price,
        )
        try:
            await notify_price_drop(
                product_id=product_id,
                title=str(product_data.get("title") or title),
                canonical_url=canonical.canonical_url,
                old_price=old_price,
                new_price=price,
                currency=str(product_data.get("currency") or currency),
            )
        except Exception:  # noqa: BLE001
            logger.exception("Notification failed for %s", product_id[:8])

    return WatchResponse(
        product_id=product_id,
        title=str(product_data.get("title") or ""),
        image_url=str(product_data.get("image_url") or ""),
        currency=str(product_data.get("currency") or ""),
        current_price=product_data.get("current_price"),
        in_stock=bool(product_data.get("in_stock")),
        poll_tier=str(product_data.get("poll_tier") or "standard"),
    )


# --------------------------------------------------------------------------- #
# PATCH /api/v1/watch/{product_id} (edit target_price / priority safely)
# --------------------------------------------------------------------------- #
@api.patch("/watch/{product_id}", response_model=WatchResponse)
async def update_watch(
    product_id: str,
    body: WatchUpdateRequest,
    request: Request,
    uid: str = Depends(get_current_uid),
) -> WatchResponse:
    db = request.app.state.db
    worker: PriceWorker = request.app.state.worker

    if not product_id or "/" in product_id or len(product_id) > 512:
        raise HTTPException(status_code=400, detail="Invalid product_id")

    def _run_transaction() -> tuple[dict[str, Any], dict[str, Any]]:
        product_ref = db.collection("products").document(product_id)
        w_ref = db.collection("users").document(uid).collection("watches").document(product_id)
        watches_col = db.collection("users").document(uid).collection("watches")

        @gcf.transactional
        def _tx(transaction: gcf.Transaction) -> tuple[dict[str, Any], dict[str, Any]]:
            watch_snap = w_ref.get(transaction=transaction)
            if not watch_snap.exists:
                raise HTTPException(status_code=404, detail="Watch not found")
            product_snap = product_ref.get(transaction=transaction)

            watch = watch_snap.to_dict() or {}
            product = product_snap.to_dict() or {}
            was_priority = bool(watch.get("is_priority"))

            watch_updates: dict[str, Any] = {}
            product_updates: dict[str, Any] = {}

            if body.clear_target_price:
                watch_updates["target_price"] = None
            elif body.target_price is not None:
                watch_updates["target_price"] = round(float(body.target_price), 2)

            if body.is_priority is not None and body.is_priority != was_priority:
                if body.is_priority:
                    priority_docs = list(
                        watches_col.where(filter=FieldFilter("is_priority", "==", True))
                        .limit(MAX_PRIORITY_WATCHES)
                        .get(transaction=transaction)
                    )
                    if len(priority_docs) >= MAX_PRIORITY_WATCHES:
                        raise HTTPException(
                            status_code=409,
                            detail=f"Priority limit reached ({MAX_PRIORITY_WATCHES} per user)",
                        )
                watch_updates["is_priority"] = body.is_priority
                if product_snap.exists:
                    delta = 1 if body.is_priority else -1
                    new_priority_count = max(0, int(product.get("priority_count") or 0) + delta)
                    product_updates["priority_count"] = new_priority_count
                    product_updates["poll_tier"] = _poll_tier(new_priority_count)

            if watch_updates:
                transaction.update(w_ref, watch_updates)
                watch = {**watch, **watch_updates}
            if product_updates and product_snap.exists:
                transaction.update(product_ref, product_updates)
                product = {**product, **product_updates}

            return product, watch

        return _tx(db.transaction())

    try:
        product_data, watch_data = await asyncio.to_thread(_run_transaction)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("Update watch transaction failed")
        raise HTTPException(status_code=500, detail="Failed to update watch")

    if product_data and not _is_client_managed(product_data):
        try:
            worker.add_product(product_id, product_data)
        except Exception:  # noqa: BLE001
            logger.exception("worker.add_product failed on update for %s", product_id)

    return WatchResponse(
        product_id=product_id,
        title=str(product_data.get("title") or watch_data.get("title") or ""),
        image_url=str(product_data.get("image_url") or watch_data.get("image_url") or ""),
        currency=str(product_data.get("currency") or watch_data.get("currency") or ""),
        current_price=product_data.get("current_price"),
        in_stock=bool(product_data.get("in_stock", True)),
        poll_tier=str(product_data.get("poll_tier") or "standard"),
    )


# --------------------------------------------------------------------------- #
# DELETE /api/v1/watch/{product_id}
# --------------------------------------------------------------------------- #
@api.delete("/watch/{product_id}")
async def delete_watch(
    product_id: str,
    request: Request,
    uid: str = Depends(get_current_uid),
) -> dict[str, Any]:
    db = request.app.state.db
    worker: PriceWorker = request.app.state.worker

    if not product_id or "/" in product_id or len(product_id) > 512:
        raise HTTPException(status_code=400, detail="Invalid product_id")

    def _run_transaction() -> int:
        product_ref = db.collection("products").document(product_id)
        w_ref = db.collection("users").document(uid).collection("watches").document(product_id)

        @gcf.transactional
        def _tx(transaction: gcf.Transaction) -> int:
            # ---- reads ----
            watch_snap = w_ref.get(transaction=transaction)
            if not watch_snap.exists:
                raise HTTPException(status_code=404, detail="Watch not found")
            product_snap = product_ref.get(transaction=transaction)

            watch = watch_snap.to_dict() or {}
            was_priority = bool(watch.get("is_priority"))

            # ---- writes ----
            transaction.delete(w_ref)

            if not product_snap.exists:
                return 0

            product = product_snap.to_dict() or {}
            subscriber_count = max(0, int(product.get("subscriber_count") or 0) - 1)
            priority_count = int(product.get("priority_count") or 0)
            if was_priority:
                priority_count = max(0, priority_count - 1)

            if subscriber_count <= 0:
                transaction.delete(product_ref)
                return 0

            transaction.update(
                product_ref,
                {
                    "subscriber_count": subscriber_count,
                    "priority_count": priority_count,
                    "poll_tier": _poll_tier(priority_count),
                },
            )
            return subscriber_count

        return _tx(db.transaction())

    try:
        remaining = await asyncio.to_thread(_run_transaction)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("Delete transaction failed")
        raise HTTPException(status_code=500, detail="Failed to delete watch")

    if remaining <= 0:
        try:
            worker.remove_product(product_id)
        except Exception:  # noqa: BLE001
            logger.exception("worker.remove_product failed for %s", product_id)
        try:
            removed_history = await asyncio.to_thread(_delete_price_history_if_orphaned, db, product_id)
            logger.info("Deleted product %s and %d history rows", product_id[:8], removed_history)
        except Exception:  # noqa: BLE001
            logger.exception("Failed deleting price_history for %s", product_id[:8])

    return {"status": "deleted", "product_id": product_id, "product_removed": remaining <= 0}


# --------------------------------------------------------------------------- #
# POST /api/v1/device-token
# --------------------------------------------------------------------------- #
@api.post("/device-token")
async def register_device_token(
    body: DeviceTokenRequest,
    request: Request,
    uid: str = Depends(get_current_uid),
) -> dict[str, str]:
    db = request.app.state.db
    token = body.fcm_token.strip()
    if not token:
        raise HTTPException(status_code=400, detail="fcm_token must not be empty")

    def _write() -> None:
        db.collection("users").document(uid).set(
            {"fcm_token": token, "updated_at": _now()},
            merge=True,
        )

    try:
        await asyncio.to_thread(_write)
    except Exception:  # noqa: BLE001
        logger.exception("device-token upsert failed")
        raise HTTPException(status_code=500, detail="Failed to store device token")

    return {"status": "ok"}


app.include_router(api)


# --------------------------------------------------------------------------- #
# GET /health (public)
# --------------------------------------------------------------------------- #
@app.get("/health")
async def health(request: Request) -> dict[str, Any]:
    worker: PriceWorker = request.app.state.worker
    return {"status": "ok", **worker.health()}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000)