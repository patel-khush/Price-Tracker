"""worker.py - keeps prices fresh.

* Active products come from ONE Firestore on_snapshot listener on
  products where subscriber_count > 0 (initial load once, then only changes) - no polling of Firestore.
* Two async polling loops: "priority" and "standard", intervals from env vars, with random jitter.
* Tier-3 (regex guess) readings must be seen twice in a row before anything is written or alerted.
* Firestore is written ONLY when price or in_stock changes.

Env vars (all optional):
  PRIORITY_POLL_SECONDS   default 300
  STANDARD_POLL_SECONDS   default 1800
  POLL_JITTER_FRACTION    default 0.2   (0.2 = +/-20% random spread)
  TIER3_CONFIRM_SECONDS   default 45    (delay before the confirming re-check)
  PRIORITY_CONCURRENCY    default 3
  STANDARD_CONCURRENCY    default 3
  WORKER_TICK_SECONDS     default 2

Standalone run:  python -m app.worker   (from the backend/ folder)
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from dataclasses import dataclass
from typing import Any

from firebase_admin import firestore as fb_firestore
from google.api_core.exceptions import NotFound
from google.cloud import firestore as gcf
from google.cloud.firestore_v1.base_query import FieldFilter

from .normalizer import domain_of
from .notifier import ensure_firebase_app, notify_price_drop
from .scraper import (
    BlockedError,
    DomainPausedError,
    ScrapeError,
    ScrapeResult,
    create_session,
    domain_health,
    get_guard,
    scrape_product,
)

log = logging.getLogger("pricetracker.worker")

PRICE_EPSILON = 0.005  # prices closer than half a paisa/cent are "the same"
MAX_BACKOFF_MULTIPLIER = 8


def _env_float(name: str, default: float, minimum: float, maximum: float = 1e9) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError:
        value = default
    return min(max(value, minimum), maximum)


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        value = int(os.getenv(name, default))
    except ValueError:
        value = default
    return max(value, minimum)


def _to_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _same_price(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) < PRICE_EPSILON


@dataclass
class Tracked:
    """In-memory state of one active product."""

    product_id: str
    canonical_url: str
    domain: str
    tier: str                       # "priority" | "standard"
    title: str
    currency: str
    current_price: float | None
    lowest_price: float | None
    highest_price: float | None
    in_stock: bool
    next_due: float                 # time.monotonic() when the next poll is due
    failures: int = 0
    pending: tuple[float | None, bool] | None = None  # unconfirmed tier-3 reading
    in_flight: bool = False


class PriceWorker:
    def __init__(self) -> None:
        self.priority_interval = _env_float("PRIORITY_POLL_SECONDS", 300, 30)
        self.standard_interval = _env_float("STANDARD_POLL_SECONDS", 1800, 60)
        self.jitter = _env_float("POLL_JITTER_FRACTION", 0.2, 0.0, 0.9)
        self.confirm_seconds = _env_float("TIER3_CONFIRM_SECONDS", 45, 5)
        self.tick = _env_float("WORKER_TICK_SECONDS", 2, 0.5, 60)
        self.priority_concurrency = _env_int("PRIORITY_CONCURRENCY", 3)
        self.standard_concurrency = _env_int("STANDARD_CONCURRENCY", 3)

        self._tracked: dict[str, Tracked] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._db: Any = None
        self._session: Any = None
        self._listener: Any = None
        self._ready: asyncio.Event | None = None
        self._loops: list[asyncio.Task] = []
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ public API
    @property
    def active_count(self) -> int:
        return len(self._tracked)

    def health(self) -> dict[str, Any]:
        return {"active_products": self.active_count, "domain_health": domain_health()}

    def add_product(self, product_id: str, data: dict[str, Any]) -> None:
        """Called by POST /api/v1/watch (same event loop) so a new product is polled at once,
        without waiting for the Firestore listener echo. Safe to call twice."""
        self._upsert(product_id, data)

    def remove_product(self, product_id: str) -> None:
        self._tracked.pop(product_id, None)

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._ready = asyncio.Event()
        ensure_firebase_app()
        self._db = fb_firestore.client()
        self._session = create_session()

        query = self._db.collection("products").where(
            filter=FieldFilter("subscriber_count", ">", 0)
        )
        self._listener = query.on_snapshot(self._on_snapshot)  # runs in its own thread

        self._loops = [
            asyncio.create_task(
                self._tier_loop("priority", asyncio.Semaphore(self.priority_concurrency)),
                name="priority-loop",
            ),
            asyncio.create_task(
                self._tier_loop("standard", asyncio.Semaphore(self.standard_concurrency)),
                name="standard-loop",
            ),
        ]
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=30)
        except asyncio.TimeoutError:
            log.warning("Initial Firestore snapshot not received within 30s; continuing.")
        log.info("Worker started with %d active products", self.active_count)

    async def stop(self) -> None:
        if self._listener is not None:
            try:
                self._listener.unsubscribe()
            except Exception:
                log.exception("Failed to unsubscribe Firestore listener")
            self._listener = None
        for task in self._loops:
            task.cancel()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._loops, *self._tasks, return_exceptions=True)
        self._loops.clear()
        self._tasks.clear()
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:
                log.exception("Failed to close HTTP session")
            self._session = None
        log.info("Worker stopped")

    # ------------------------------------------------------------------ Firestore listener
    def _on_snapshot(self, docs: Any, changes: Any, read_time: Any) -> None:
        """Runs in the Firestore listener THREAD: copy the data, then hand it to the event loop."""
        try:
            payload = [
                (change.type.name, change.document.id, change.document.to_dict() or {})
                for change in changes
            ]
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._apply_changes, payload)
        except Exception:
            log.exception("Error while handling Firestore snapshot")

    def _apply_changes(self, payload: list[tuple[str, str, dict[str, Any]]]) -> None:
        for kind, product_id, data in payload:
            if kind == "REMOVED":
                self._tracked.pop(product_id, None)
            else:  # ADDED or MODIFIED
                self._upsert(product_id, data)
        if self._ready is not None and not self._ready.is_set():
            self._ready.set()

    def _interval_for(self, tier: str) -> float:
        return self.priority_interval if tier == "priority" else self.standard_interval

    def _jittered(self, seconds: float) -> float:
        return seconds * random.uniform(1.0 - self.jitter, 1.0 + self.jitter)

    def _upsert(self, product_id: str, data: dict[str, Any]) -> None:
        url = data.get("canonical_url")
        if not url or not isinstance(url, str):
            return
        if int(data.get("subscriber_count", 1) or 0) <= 0:
            self._tracked.pop(product_id, None)
            return
        domain = str(data.get("domain") or domain_of(url)).lower()
        if data.get("fetch_mode") == "client" or domain == "flipkart.com" or domain.endswith(".flipkart.com"):
            self._tracked.pop(product_id, None)
            return
        tier = "priority" if data.get("poll_tier") == "priority" else "standard"
        now = time.monotonic()
        existing = self._tracked.get(product_id)

        fields = {
            "canonical_url": url,
            "domain": data.get("domain") or domain_of(url),
            "title": data.get("title") or "",
            "currency": data.get("currency") or "INR",
            "current_price": _to_float(data.get("current_price")),
            "lowest_price": _to_float(data.get("lowest_price")),
            "highest_price": _to_float(data.get("highest_price")),
            "in_stock": bool(data.get("in_stock", True)),
        }
        if existing is None:
            interval = self._interval_for(tier)
            self._tracked[product_id] = Tracked(
                product_id=product_id,
                tier=tier,
                next_due=now + random.uniform(5.0, max(interval, 6.0)),  # spread startup load
                **fields,
            )
            return

        for name, value in fields.items():
            setattr(existing, name, value)
        if existing.tier != tier:
            existing.tier = tier
            if tier == "priority":  # promoted: poll soon
                existing.next_due = min(existing.next_due, now + self._jittered(self.priority_interval))

    # ------------------------------------------------------------------ polling loops
    async def _tier_loop(self, tier: str, semaphore: asyncio.Semaphore) -> None:
        while True:
            now = time.monotonic()
            for item in list(self._tracked.values()):
                if item.tier == tier and not item.in_flight and item.next_due <= now:
                    item.in_flight = True
                    task = asyncio.create_task(self._poll_one(item, semaphore))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
            await asyncio.sleep(self.tick)

    def _schedule_normal(self, item: Tracked, multiplier: float = 1.0) -> None:
        item.next_due = time.monotonic() + self._jittered(self._interval_for(item.tier) * multiplier)

    async def _poll_one(self, item: Tracked, semaphore: asyncio.Semaphore) -> None:
        try:
            async with semaphore:
                if self._tracked.get(item.product_id) is not item:
                    return  # unsubscribed while waiting
                try:
                    result = await scrape_product(self._session, item.canonical_url)
                except (BlockedError, DomainPausedError) as exc:
                    paused = get_guard(domain_of(item.canonical_url)).paused_for()
                    item.next_due = time.monotonic() + max(paused, 5.0) + random.uniform(0, 15)
                    log.warning("Domain blocked/paused for %s: %s", item.product_id[:8], exc)
                    return
                except ScrapeError as exc:
                    self._back_off(item)
                    log.warning("Scrape failed for %s: %s", item.product_id[:8], exc)
                    return
                except Exception:
                    self._back_off(item)
                    log.exception("Unexpected scrape error for %s", item.product_id[:8])
                    return
                item.failures = 0
                await self._handle_result(item, result)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Poll handling failed for %s", item.product_id[:8])
            self._back_off(item)
        finally:
            item.in_flight = False

    def _back_off(self, item: Tracked) -> None:
        item.failures += 1
        self._schedule_normal(item, min(2 ** item.failures, MAX_BACKOFF_MULTIPLIER))

    # ------------------------------------------------------------------ result handling
    async def _handle_result(self, item: Tracked, result: ScrapeResult) -> None:
        new_price = result.price if result.price is not None else item.current_price
        price_changed = result.price is not None and not _same_price(result.price, item.current_price)
        stock_changed = result.in_stock != item.in_stock

        if not price_changed and not stock_changed:
            item.pending = None
            self._schedule_normal(item)
            return

        if result.source_tier == 3:
            reading = (new_price, result.in_stock)
            pending = item.pending
            confirmed = (
                pending is not None
                and _same_price(pending[0], reading[0])
                and pending[1] == reading[1]
            )
            if not confirmed:
                item.pending = reading
                item.next_due = time.monotonic() + self._jittered(self.confirm_seconds)
                log.info("Tier-3 change for %s needs confirmation", item.product_id[:8])
                return
        item.pending = None

        await self._commit(item, result, new_price, price_changed)
        self._schedule_normal(item)

    async def _commit(
        self,
        item: Tracked,
        result: ScrapeResult,
        new_price: float | None,
        price_changed: bool,
    ) -> None:
        old_price = item.current_price
        update: dict[str, Any] = {
            "in_stock": result.in_stock,
            "last_changed_at": gcf.SERVER_TIMESTAMP,
        }
        lowest, highest = item.lowest_price, item.highest_price
        if price_changed and new_price is not None:
            lowest = new_price if lowest is None else min(lowest, new_price)
            highest = new_price if highest is None else max(highest, new_price)
            update.update(
                {
                    "current_price": new_price,
                    "lowest_price": lowest,
                    "highest_price": highest,
                    "last_checked_at": gcf.SERVER_TIMESTAMP,  # schema: only updated on price change
                }
            )

        doc_ref = self._db.collection("products").document(item.product_id)
        try:
            await asyncio.to_thread(doc_ref.update, update)
        except NotFound:
            log.warning("Product %s no longer exists; dropping it", item.product_id[:8])
            self._tracked.pop(item.product_id, None)
            return
        except Exception:
            log.exception("Firestore write failed for %s (will retry next poll)", item.product_id[:8])
            return

        item.in_stock = result.in_stock
        if price_changed and new_price is not None:
            item.current_price = new_price
            item.lowest_price = lowest
            item.highest_price = highest
        log.info(
            "Updated %s price %s -> %s in_stock=%s",
            item.product_id[:8], old_price, item.current_price, item.in_stock,
        )

        if (
            price_changed
            and new_price is not None
            and old_price is not None
            and new_price < old_price
        ):
            try:
                await notify_price_drop(
                    product_id=item.product_id,
                    title=item.title,
                    canonical_url=item.canonical_url,
                    old_price=old_price,
                    new_price=new_price,
                    currency=result.currency or item.currency,
                )
            except Exception:
                log.exception("Notification failed for %s", item.product_id[:8])


# ---------------------------------------------------------------------- standalone entry point
async def _main() -> None:
    worker = PriceWorker()
    await worker.start()
    try:
        await asyncio.Event().wait()
    finally:
        await worker.stop()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass