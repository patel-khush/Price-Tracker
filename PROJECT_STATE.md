# Price Tracker — Shared Architecture & Contracts

## 1. Identifiers & Paths
- Android Package Name: `com.khush.pricetracker`
- Backend Root: `backend/app/` (Python 3.12+, FastAPI running on `127.0.0.1:8000`)
- Deploy Root: `deploy/` (Oracle Cloud Always Free Ubuntu 24.04 + Nginx + Certbot via `<ORACLE_PUBLIC_IP>.sslip.io`)

## 2. Firestore Schema (Spark Plan — Minimize Reads/Writes)
- `products/{product_id}`:
  - `product_id` (string), `canonical_url` (string), `domain` (string), `title` (string), `image_url` (string), `currency` (string)
  - `current_price` (float | null), `lowest_price` (float | null), `highest_price` (float | null), `in_stock` (bool)
  - `subscriber_count` (int), `poll_tier` ("priority" | "standard"), `priority_count` (int)
  - `last_checked_at` (timestamp — updated only when price changes), `last_changed_at` (timestamp)
- `users/{uid}`:
  - `fcm_token` (string), `updated_at` (timestamp)
- `users/{uid}/watches/{product_id}`:
  - `product_id` (string), `canonical_url` (string), `title` (string), `image_url` (string), `currency` (string)
  - `initial_price` (float | null), `target_price` (float | null), `alert_enabled` (bool), `is_priority` (bool), `created_at` (timestamp)
  - `current_price` is NOT stored in `watches`; Android listens directly to watched `products/{product_id}` documents.

## 3. Completed Backend Exports (Do Not Rewrite)
- `app.normalizer`:
  - `canonicalize(url: str) -> CanonicalProduct` (fields: `product_id`, `canonical_url`, `domain`, `store`; raises `InvalidProductURL`)
  - `domain_of(url: str) -> str`
- `app.scraper`:
  - `create_session() -> AsyncSession`
  - `resolve_short_url(session, url: str) -> str`
  - `scrape_product(session, url: str) -> ScrapeResult` (fields: `title`, `price`, `currency`, `image_url`, `in_stock`, `source_tier`; raises `PriceNotFoundError`, `BlockedError`)
  - `domain_health() -> dict`
- `app.notifier`:
  - `ensure_firebase_app() -> firebase_admin.App` (reads `FIREBASE_CREDENTIALS` or `GOOGLE_APPLICATION_CREDENTIALS`)
- `app.worker`:
  - `PriceWorker` class with:
    - `await worker.start()` / `await worker.stop()`
    - `worker.add_product(product_id: str, data: dict)`
    - `worker.remove_product(product_id: str)`
    - `worker.health() -> dict` (`{"active_products": int, "domain_health": dict}`)
  - Env vars: `FIREBASE_CREDENTIALS`, `PRIORITY_POLL_SECONDS` (300), `STANDARD_POLL_SECONDS` (1800), `POLL_JITTER_FRACTION` (0.2), `TIER3_CONFIRM_SECONDS` (45), `PRIORITY_CONCURRENCY` (3), `STANDARD_CONCURRENCY` (3), `WORKER_TICK_SECONDS` (2).

## 4. REST API Contract (Header: `Authorization: Bearer <firebase_id_token>`)
- `POST /api/v1/watch`:
  - Body: `{ "url": string, "target_price": float | null, "is_priority": bool }`
  - Enforces max 2 priority items per user; resolves short links, canonicalizes URL, validates DNS resolution against private/loopback/link-local IPs, performs immediate live scrape, updates Firestore in a transaction, and calls `worker.add_product(product_id, data)`.
  - Response: `{ "product_id": string, "title": string, "image_url": string, "currency": string, "current_price": float | null, "in_stock": bool, "poll_tier": string }`
- `DELETE /api/v1/watch/{product_id}`:
  - Deletes `users/{uid}/watches/{product_id}` and decrements `subscriber_count` (and `priority_count` if `is_priority` was true, updating `poll_tier` to `"standard"` if `priority_count == 0`). Calls `worker.remove_product(product_id)` if `subscriber_count <= 0`.
- `POST /api/v1/device-token`:
  - Body: `{ "fcm_token": string }` -> upserts `users/{uid}` with `fcm_token` and `updated_at`.
- `GET /health`:
  - Public endpoint returning `{ "status": "ok", **worker.health() }`.