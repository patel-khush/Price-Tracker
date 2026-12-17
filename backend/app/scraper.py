"""scraper.py - downloads a product page politely and extracts title, image, price, stock.

Three extraction tiers (best -> worst):
  Tier 1: schema.org Product data in <script type="application/ld+json">
  Tier 2: store-specific CSS selectors + OpenGraph <meta> tags
  Tier 3: regex search for a currency amount inside "price"-like elements
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

from .normalizer import domain_of, host_of, is_known_store_host, is_short_link_host

log = logging.getLogger(__name__)

# ----------------------------------------------------------------------------- settings
MAX_CONCURRENT_PER_DOMAIN = 2   # at most 2 simultaneous requests to one website
MIN_STAGGER_SECONDS = 1.5       # at least 1.5s between request STARTS to one website
PAUSE_SECONDS = 120             # circuit breaker: stop hitting a website this long when blocked
REQUEST_TIMEOUT = 20            # give up on a download after 20 seconds
MAX_REASONABLE_PRICE = 1_000_000_000
BLOCK_STATUSES = {403, 429, 503}  # 403 added: WAFs (bot shields) often answer 403 instead of 429


# ----------------------------------------------------------------------------- errors
class ScrapeError(Exception):
    """Base class: something went wrong while scraping."""


class BlockedError(ScrapeError):
    """The site rate-limited us or showed a CAPTCHA. The circuit breaker was tripped."""


class DomainPausedError(ScrapeError):
    """We did not even try: this domain is paused by the circuit breaker."""


class PriceNotFoundError(ScrapeError):
    """The page downloaded fine but no valid price could be found."""


@dataclass
class ScrapeResult:
    title: str | None
    image_url: str | None
    price: float | None      # None only when the product is out of stock and shows no price
    currency: str
    in_stock: bool
    source_tier: int | None  # 1, 2 or 3. Tier 3 is a guess: the worker should double-check it.


# ----------------------------------------------------------------------------- domain guard
class DomainGuard:
    """Per-website traffic controller: concurrency limit, stagger, circuit breaker, health."""

    def __init__(self, domain: str) -> None:
        self.domain = domain
        self.semaphore = asyncio.Semaphore(MAX_CONCURRENT_PER_DOMAIN)  # counts free "slots"
        self._stagger_lock = asyncio.Lock()
        self._last_request_at = 0.0          # time.monotonic() of the last request start
        self.paused_until = 0.0              # time.monotonic() until which we stay away
        self.consecutive_failures = 0
        self.last_success_wall: float | None = None   # time.time() of last good download
        self.last_block_reason: str | None = None

    def paused_for(self) -> float:
        return max(0.0, self.paused_until - time.monotonic())

    def trip(self, reason: str) -> None:
        self.paused_until = time.monotonic() + PAUSE_SECONDS
        self.consecutive_failures += 1
        self.last_block_reason = reason

    def record_failure(self) -> None:
        self.consecutive_failures += 1

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.last_success_wall = time.time()

    async def wait_turn(self) -> None:
        """Hold the lock while sleeping so request starts are spaced >= MIN_STAGGER_SECONDS."""
        async with self._stagger_lock:
            wait = self._last_request_at + MIN_STAGGER_SECONDS - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request_at = time.monotonic()

    def snapshot(self) -> dict[str, Any]:
        return {
            "paused_for_seconds": round(self.paused_for(), 1),
            "consecutive_failures": self.consecutive_failures,
            "last_success_at": self.last_success_wall,
            "last_block_reason": self.last_block_reason,
        }


_GUARDS: dict[str, DomainGuard] = {}


def get_guard(domain: str) -> DomainGuard:
    if domain not in _GUARDS:
        _GUARDS[domain] = DomainGuard(domain)
    return _GUARDS[domain]


def domain_health() -> dict[str, dict[str, Any]]:
    """Used by GET /health in Stage 3."""
    return {domain: guard.snapshot() for domain, guard in _GUARDS.items()}


# ----------------------------------------------------------------------------- downloading
def create_session() -> AsyncSession:
    """One shared session. impersonate='chrome' makes the TLS/HTTP2 handshake look like real Chrome."""
    return AsyncSession(
        impersonate="chrome",
        timeout=REQUEST_TIMEOUT,
        headers={"Accept-Language": "en-IN,en;q=0.9"},
        allow_redirects=True,
        max_redirects=5,
    )


_STRONG_CAPTCHA_MARKERS = (
    "enter the characters you see below",
    "type the characters you see in this image",
    "/errors/validatecaptcha",
    "make sure you're not a robot",
    "to discuss automated access to amazon data",
    "verify you are human",
    "unusual traffic from your computer",
)
_WEAK_CAPTCHA_MARKERS = ("captcha", "are you a human", "access denied", "request blocked")


def looks_like_captcha(html: str) -> bool:
    lowered = html[:200_000].lower()
    if any(marker in lowered for marker in _STRONG_CAPTCHA_MARKERS):
        return True
    # Weak words also appear on normal big pages (scripts mention "captcha"), so only trust
    # them on SMALL pages, which is what block pages look like.
    return len(html) < 20_000 and any(marker in lowered for marker in _WEAK_CAPTCHA_MARKERS)


async def fetch_html(session: AsyncSession, url: str) -> str:
    guard = get_guard(domain_of(url))
    remaining = guard.paused_for()
    if remaining > 0:
        raise DomainPausedError(f"{guard.domain} is paused for another {remaining:.0f}s")

    async with guard.semaphore:          # wait for a free slot (max 2 at once)
        await guard.wait_turn()          # then respect the 1.5s stagger
        try:
            response = await session.get(url)
        except Exception as exc:         # timeouts, DNS errors, connection resets...
            guard.record_failure()
            raise ScrapeError(f"network error for {url}: {exc}") from exc

    status = response.status_code
    html = response.text or ""
    log.warning(
        "FETCH %s -> status=%s len=%s snippet=%r",
        response.url, status, len(html), html[:250],
    )
    if status in BLOCK_STATUSES:
        guard.trip(f"HTTP {status}")
        raise BlockedError(f"{guard.domain} answered HTTP {status}")
    if status >= 400:
        guard.record_failure()
        raise ScrapeError(f"HTTP {status} for {url}")

    if looks_like_captcha(html):
        guard.trip("captcha")
        raise BlockedError(f"{guard.domain} showed a CAPTCHA")
    guard.record_success()
    return html


async def resolve_short_url(session: AsyncSession, url: str, max_hops: int = 5) -> str:
    """Follow share links (amzn.in/d/..., dl.flipkart.com/...) by hand, ONE hop at a time, so we
    can refuse to follow a redirect that leaves the stores we support."""
    current = url
    for _ in range(max_hops):
        host = host_of(current)
        if not is_short_link_host(host):
            return current
        guard = get_guard(host)
        remaining = guard.paused_for()
        if remaining > 0:
            raise DomainPausedError(f"{host} is paused for another {remaining:.0f}s")
        async with guard.semaphore:
            await guard.wait_turn()
            try:
                response = await session.get(current, allow_redirects=False)
            except Exception as exc:
                guard.record_failure()
                raise ScrapeError(f"could not open short link: {exc}") from exc
        location = response.headers.get("location")
        if response.status_code in (301, 302, 303, 307, 308) and location:
            nxt = urljoin(current, location)
            nxt_host = host_of(nxt)
            if not (is_short_link_host(nxt_host) or is_known_store_host(nxt_host)):
                raise ScrapeError("The short link redirects to a site we do not support.")
            current = nxt
            continue
        raise ScrapeError(f"Short link did not redirect (HTTP {response.status_code}).")
    raise ScrapeError("Short link redirected too many times.")


# ----------------------------------------------------------------------------- price parsing
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
_CURRENCY_PRICE = re.compile(
    r"(?:₹|\$|€|£|(?<![A-Za-z])(?:Rs\.?|INR|USD))\s*(\d[\d,]*(?:\.\d+)?)", re.I
)


def parse_price(value: Any) -> float | None:
    """'₹1,29,999.00' -> 129999.0. Returns None for 0, negative, NaN, infinity or no number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        match = _NUMBER.search(str(value))
        if not match:
            return None
        token = match.group(0).rstrip(",")
        if "." in token:
            token = token.replace(",", "")             # '1,29,999.00' -> '129999.00'
        elif "," in token:
            head, _, tail = token.rpartition(",")
            if len(tail) in (1, 2):                    # '12,50' -> decimal comma
                token = head.replace(",", "") + "." + tail
            else:                                      # '1,29,999' -> thousands commas
                token = token.replace(",", "")
        try:
            number = float(token)
        except ValueError:
            return None
    if not math.isfinite(number) or number <= 0 or number > MAX_REASONABLE_PRICE:
        return None
    return round(number, 2)


def detect_currency(text: Any, default: str) -> str:
    if not text:
        return default
    t = str(text)
    if "₹" in t or re.search(r"(?<![A-Za-z])(?:rs\.?|inr)(?![A-Za-z])", t, re.I):
        return "INR"
    if "$" in t or re.search(r"(?<![A-Za-z])usd(?![A-Za-z])", t, re.I):
        return "USD"
    if "€" in t:
        return "EUR"
    if "£" in t:
        return "GBP"
    return default


def default_currency_for(domain: str) -> str:
    return "USD" if domain == "amazon.com" else "INR"  # fallback guess when a page does not say


# ----------------------------------------------------------------------------- extraction helpers
@dataclass
class _Partial:
    title: str | None = None
    image_url: str | None = None
    price: float | None = None
    currency: str | None = None
    in_stock: bool | None = None   # None = "this tier does not know"


_OUT_WORDS = ("outofstock", "soldout", "discontinued")
_IN_WORDS = ("instock", "limitedavailability", "onlineonly", "instoreonly", "backorder", "preorder")


def availability_to_bool(value: Any) -> bool | None:
    if not value:
        return None
    text = str(value).lower().rsplit("/", 1)[-1].replace("_", "").replace(" ", "")
    if any(w in text for w in _OUT_WORDS):
        return False
    if any(w in text for w in _IN_WORDS):
        return True
    return None


def _clean_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return " ".join(value.split())
    return None


def _first_image(value: Any, base_url: str) -> str | None:
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("url")
    text = _clean_text(value)
    return urljoin(base_url, text) if text else None


def _meta(soup: BeautifulSoup, *names: str) -> str | None:
    for name in names:
        for attr in ("property", "name", "itemprop"):
            tag = soup.find("meta", attrs={attr: name})
            if tag and tag.get("content"):
                return str(tag["content"]).strip()
    return None


# ----------------------------------------------------------------------------- Tier 1
def _walk_json(data: Any):
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            yield node
            graph = node.get("@graph")
            if isinstance(graph, (list, dict)):
                stack.append(graph)


def _is_product(node: dict) -> bool:
    types = node.get("@type")
    types = types if isinstance(types, list) else [types]
    return any(t in ("Product", "ProductGroup") for t in types if isinstance(t, str))


def _read_offers(offers: Any):
    candidates = offers if isinstance(offers, list) else [offers]
    for offer in candidates:
        if not isinstance(offer, dict):
            continue
        spec = offer.get("priceSpecification")
        spec = spec if isinstance(spec, dict) else {}
        for raw in (offer.get("price"), offer.get("lowPrice"), spec.get("price")):
            price = parse_price(raw)
            if price is not None:
                currency = offer.get("priceCurrency") or spec.get("priceCurrency")
                return price, currency, availability_to_bool(offer.get("availability"))
    return None, None, None


def parse_json_ld(soup: BeautifulSoup, base_url: str) -> _Partial:
    out = _Partial()
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for node in _walk_json(data):
            if not _is_product(node):
                continue
            source = node
            if "offers" not in node and isinstance(node.get("hasVariant"), list) and node["hasVariant"]:
                variant = node["hasVariant"][0]
                if isinstance(variant, dict):
                    source = variant
            out.title = out.title or _clean_text(node.get("name"))
            out.image_url = out.image_url or _first_image(node.get("image") or source.get("image"), base_url)
            if out.price is None:
                price, currency, stock = _read_offers(source.get("offers"))
                if price is not None:
                    out.price, out.currency, out.in_stock = price, currency, stock
        if out.price is not None:
            break
    return out


# ----------------------------------------------------------------------------- Tier 2
_AMAZON_PRICE_SELECTORS = (
    "#corePriceDisplay_desktop_feature_div span.a-price:not(.a-text-price) span.a-offscreen",
    "#corePrice_feature_div span.a-price:not(.a-text-price) span.a-offscreen",
    "#apex_desktop span.a-price:not(.a-text-price) span.a-offscreen",
    "#priceblock_ourprice", "#priceblock_dealprice", "#priceblock_saleprice",
    "#corePriceDisplay_desktop_feature_div span.a-price-whole",
    "#corePriceDisplay_desktop_feature_div",
)
_FLIPKART_PRICE_SELECTORS = ("div.Nx9bqj", "div._30jeq3")
_OOS_TEXT = re.compile(r"^\s*(sold out|currently unavailable|out of stock)\s*$", re.I)


def _price_from_selectors(soup: BeautifulSoup, selectors, default_currency: str):
    for selector in selectors:
        element = soup.select_one(selector)
        if not element:
            continue
        text = element.get_text(" ", strip=True)
        match = _CURRENCY_PRICE.search(text)  # prefer 'symbol + number' (skips '-14%')
        price = parse_price(match.group(1)) if match else parse_price(text)
        if price is not None:
            return price, detect_currency(match.group(0) if match else text, default_currency)
    return None, None


def parse_site_specific(soup: BeautifulSoup, domain: str, base_url: str) -> _Partial:
    out = _Partial()
    default = default_currency_for(domain)
    if domain in ("amazon.in", "amazon.com"):
        out.price, out.currency = _price_from_selectors(soup, _AMAZON_PRICE_SELECTORS, default)
        title = soup.select_one("#productTitle")
        out.title = _clean_text(title.get_text()) if title else None
        image = soup.select_one("#landingImage") or soup.select_one("#imgBlkFront")
        if image:
            out.image_url = _first_image(image.get("data-old-hires") or image.get("src"), base_url)
        availability = soup.select_one("#availability")
        if soup.select_one("#outOfStock") or (
            availability and "currently unavailable" in availability.get_text().lower()
        ):
            out.in_stock = False
    elif domain == "flipkart.com":
        out.price, out.currency = _price_from_selectors(soup, _FLIPKART_PRICE_SELECTORS, default)
        title = soup.select_one("span.VU-ZEz") or soup.select_one("span.B_NuCI")
        out.title = _clean_text(title.get_text()) if title else None
    if out.in_stock is None and soup.find(string=_OOS_TEXT):
        out.in_stock = False
    return out


def parse_opengraph(soup: BeautifulSoup, base_url: str, default_currency: str) -> _Partial:
    amount = _meta(soup, "product:price:amount", "og:price:amount", "price")
    currency = _meta(soup, "product:price:currency", "og:price:currency", "priceCurrency")
    return _Partial(
        title=_clean_text(_meta(soup, "og:title", "twitter:title")),
        image_url=_first_image(_meta(soup, "og:image", "twitter:image"), base_url),
        price=parse_price(amount),
        currency=currency or detect_currency(amount, default_currency) if amount else None,
        in_stock=availability_to_bool(_meta(soup, "product:availability", "og:availability")),
    )


# ----------------------------------------------------------------------------- Tier 3
_PRICE_ATTR = re.compile(r"price", re.I)
_SKIP_CLASS = re.compile(
    r"(?:^|[\s_-])(?:strike\w*|old|mrp|was|original|list|compare|cut|save\w*|discount\w*|emi)(?:$|[\s_-])",
    re.I,
)


def parse_regex_fallback(soup: BeautifulSoup, default_currency: str) -> _Partial:
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()  # so we only look at text a visitor can see
    elements = soup.find_all(attrs={"class": _PRICE_ATTR})[:40] + soup.find_all(attrs={"id": _PRICE_ATTR})[:10]
    for element in elements:
        classes = " ".join(element.get("class", []))
        if _SKIP_CLASS.search(classes):
            continue
        match = _CURRENCY_PRICE.search(element.get_text(" ", strip=True))
        if match:
            price = parse_price(match.group(1))
            if price is not None:
                return _Partial(price=price, currency=detect_currency(match.group(0), default_currency))
    return _Partial()


# ----------------------------------------------------------------------------- putting it together
def extract(html: str, url: str, domain: str) -> ScrapeResult:
    """Pure function (no network): HTML in, ScrapeResult out. Raises PriceNotFoundError."""
    soup = BeautifulSoup(html, "lxml")
    default = default_currency_for(domain)

    tiers: list[tuple[int, _Partial]] = [
        (1, parse_json_ld(soup, url)),
        (2, parse_site_specific(soup, domain, url)),
        (2, parse_opengraph(soup, url, default)),
    ]
    if not any(p.price is not None for _, p in tiers):
        tiers.append((3, parse_regex_fallback(soup, default)))

    price = currency = tier = None
    for number, partial in tiers:
        if partial.price is not None:
            price, currency, tier = partial.price, partial.currency, number
            break
    title = next((p.title for _, p in tiers if p.title), None)
    if not title and soup.title and soup.title.string:
        title = _clean_text(soup.title.string)
    image_url = next((p.image_url for _, p in tiers if p.image_url), None)
    stock_flags = [p.in_stock for _, p in tiers if p.in_stock is not None]
    in_stock = stock_flags[0] if stock_flags else True

    if price is None:
        if stock_flags and stock_flags[0] is False:  # out of stock pages often show no price
            return ScrapeResult(title, image_url, None, default, False, None)
        raise PriceNotFoundError(f"No valid price found on {url}")
    return ScrapeResult(title, image_url, price, currency or default, in_stock, tier)


async def scrape_product(session: AsyncSession, url: str) -> ScrapeResult:
    """Download + extract. Parsing runs in a worker thread so a slow parse cannot freeze the
    event loop (the thing that keeps all other scrapes and the web server responsive)."""
    html = await fetch_html(session, url)
    return await asyncio.to_thread(extract, html, url, domain_of(url))