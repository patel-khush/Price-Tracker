"""normalizer.py - turns messy shared product links into ONE clean, stable identity.

Why: 100 users may share 100 different links to the same phone (different tracking
junk, different slugs). We need them all to produce the SAME product_id so the
scraper fetches that product only once.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit

MAX_URL_LENGTH = 2048  # reject absurdly long input


class InvalidProductURL(ValueError):
    """Raised when a link cannot be used (bad scheme, private address, not a product page...)."""


# Query parameters that only exist for tracking/affiliate purposes (compared in lowercase).
TRACKING_PARAMS = frozenset({
    "ref", "ref_", "tag", "affid", "aff_id", "affiliate", "qid", "sr", "psc",
    "fbclid", "gclid", "msclkid", "igshid", "mc_cid", "mc_eid", "cmpid", "spm",
    "_encoding", "linkcode", "linkid", "camp", "creative", "creativeasin",
    "otracker", "otracker1", "lid", "marketplace", "srno", "iid", "ssid",
    "source", "campaign", "pageuri",
})
# Any parameter STARTING with one of these is also tracking (utm_source, utm_medium, ...).
TRACKING_PREFIXES = ("utm_", "pf_rd_", "pd_rd_", "hsa_", "ga_", "affext")

# Short links that must be followed (redirected) to find the real product page.
SHORT_LINK_HOSTS = frozenset({
    "amzn.in", "amzn.to", "amzn.com", "a.co",
    "dl.flipkart.com", "fkrt.it", "fkrt.cc", "myntr.it",
})

STORE_BASE_DOMAINS = ("amazon.in", "amazon.com", "flipkart.com", "myntra.com", "croma.com", "ajio.com")

_AMAZON_ASIN = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Za-z0-9]{10})(?=/|$)", re.I)
_FLIPKART_PATH = re.compile(r"^/(?P<slug>[^/]+)/p/(?P<itm>itm[a-z0-9]+)/?$", re.I)
_MYNTRA_ID = re.compile(r"/(\d{5,12})(?:/buy)?/?$")
_CROMA_PATH = re.compile(r"^(?P<prefix>/.+)/p/(?P<id>\d+)/?$")
_AJIO_PATH = re.compile(r"^(?P<prefix>/.+)/p/(?P<id>[A-Za-z0-9_]+)/?$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9]+$")


@dataclass(frozen=True)
class CanonicalProduct:
    product_id: str     # SHA-256 hex of the identity key (64 characters)
    canonical_url: str  # clean URL the scraper will download
    domain: str         # e.g. "amazon.in" (used for per-domain rate limits)
    store: str          # "amazon", "flipkart", "myntra", "croma", "ajio" or "generic"


def _clean_host(host: str) -> str:
    """Lowercase a hostname and drop a leading 'www.' or 'm.'."""
    host = host.lower().rstrip(".")
    for prefix in ("www.", "m."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host


def _matches(host: str, base: str) -> bool:
    """True for 'amazon.in' and 'smile.amazon.in', but NOT 'evilamazon.in'."""
    return host == base or host.endswith("." + base)


def host_of(url: str) -> str:
    """Clean hostname of a URL, or '' if it has none."""
    try:
        return _clean_host(urlsplit(url).hostname or "")
    except ValueError:
        return ""


def domain_of(url: str) -> str:
    """The key used for per-domain concurrency limits and the circuit breaker."""
    host = host_of(url)
    for base in STORE_BASE_DOMAINS:
        if _matches(host, base):
            return base
    return host


def is_short_link_host(host: str) -> bool:
    return _clean_host(host) in SHORT_LINK_HOSTS


def is_known_store_host(host: str) -> bool:
    host = _clean_host(host)
    return any(_matches(host, base) for base in STORE_BASE_DOMAINS)


def _reject_private_host(host: str) -> None:
    """Safety: our server downloads whatever URL a user sends, so refuse addresses that point
    inside our own machine/network (an attack called SSRF)."""
    if "." not in host or host == "localhost" or host.endswith((".local", ".localhost", ".internal")):
        raise InvalidProductURL("That link does not point to a public website.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return  # not an IP address -> it's a normal hostname, good
    # No exception means it WAS an IP address; raising here (outside the try) avoids the
    # trap where InvalidProductURL, being a ValueError, would be swallowed by the except above.
    raise InvalidProductURL("Links that use raw IP addresses are not allowed.")


def _parse(raw_url: str):
    raw = (raw_url or "").strip()
    if not raw or len(raw) > MAX_URL_LENGTH:
        raise InvalidProductURL("The link is empty or too long.")
    if "://" not in raw:
        raw = "https://" + raw  # allow "amazon.in/dp/..." pasted without https://
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        raise InvalidProductURL("Only http/https links are supported.")
    if parts.username or parts.password:
        raise InvalidProductURL("Links containing a username/password are not allowed.")
    try:
        port = parts.port
    except ValueError:
        raise InvalidProductURL("The link has an invalid port.") from None
    if port not in (None, 80, 443):
        raise InvalidProductURL("Only standard web ports are allowed.")
    if not parts.hostname:
        raise InvalidProductURL("The link has no website name.")
    host = _clean_host(parts.hostname)
    _reject_private_host(host)
    return parts, host


def _is_tracking(key: str) -> bool:
    key = key.lower()
    return key in TRACKING_PARAMS or key.startswith(TRACKING_PREFIXES)


def _clean_query(query: str) -> list[tuple[str, str]]:
    """Keep only meaningful query parameters, sorted so order never changes the identity."""
    pairs = parse_qsl(query, keep_blank_values=False)
    return sorted((k, v) for k, v in pairs if not _is_tracking(k))


def _finish(key: str, canonical_url: str, domain: str, store: str) -> CanonicalProduct:
    product_id = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return CanonicalProduct(product_id, canonical_url, domain, store)


def canonicalize(raw_url: str) -> CanonicalProduct:
    """Main entry point: messy URL in, CanonicalProduct out (or InvalidProductURL)."""
    parts, host = _parse(raw_url)
    path = parts.path or "/"

    # ---- Amazon: everything collapses to https://www.amazon.in/dp/<ASIN> ----
    for base in ("amazon.in", "amazon.com"):
        if _matches(host, base):
            m = _AMAZON_ASIN.search(path)
            if not m:
                raise InvalidProductURL("Amazon link must contain /dp/<product code>.")
            asin = m.group(1).upper()
            return _finish(f"{base}/dp/{asin}", f"https://www.{base}/dp/{asin}", base, "amazon")

    # ---- Flipkart: /<slug>/p/<itm...> ; the ?pid= value identifies the exact variant ----
    if _matches(host, "flipkart.com"):
        m = _FLIPKART_PATH.match(path)
        if not m:
            raise InvalidProductURL("That does not look like a Flipkart product page (/p/itm...).")
        slug, itm = m.group("slug"), m.group("itm")
        pid = dict(parse_qsl(parts.query)).get("pid", "")
        pid = pid if _SAFE_ID.match(pid) else ""
        url = f"https://www.flipkart.com/{slug}/p/{itm}" + (f"?pid={pid}" if pid else "")
        key = f"flipkart.com/p/{itm.lower()}" + (f"?pid={pid.upper()}" if pid else "")
        return _finish(key, url, "flipkart.com", "flipkart")

    # ---- Myntra: the numeric product id just before /buy ----
    if _matches(host, "myntra.com"):
        m = _MYNTRA_ID.search(path)
        if not m:
            raise InvalidProductURL("That does not look like a Myntra product page.")
        return _finish(f"myntra.com/{m.group(1)}", f"https://www.myntra.com{path.rstrip('/')}",
                       "myntra.com", "myntra")

    # ---- Croma: /<name>/p/<number> ----
    if _matches(host, "croma.com"):
        m = _CROMA_PATH.match(path)
        if not m:
            raise InvalidProductURL("That does not look like a Croma product page (/p/<number>).")
        return _finish(f"croma.com/p/{m.group('id')}",
                       f"https://www.croma.com{m.group('prefix')}/p/{m.group('id')}",
                       "croma.com", "croma")

    # ---- Ajio: /<name>/p/<code> ----
    if _matches(host, "ajio.com"):
        m = _AJIO_PATH.match(path)
        if not m:
            raise InvalidProductURL("That does not look like an Ajio product page (/p/<code>).")
        return _finish(f"ajio.com/p/{m.group('id').lower()}",
                       f"https://www.ajio.com{m.group('prefix')}/p/{m.group('id')}",
                       "ajio.com", "ajio")

    # ---- Any other shop: strip tracking junk, keep the rest ----
    if path in ("", "/"):
        raise InvalidProductURL("That looks like a website homepage, not a product page.")
    clean_path = path.rstrip("/") or "/"
    query = urlencode(_clean_query(parts.query))
    suffix = f"?{query}" if query else ""
    fetch_host = (parts.hostname or host).lower()
    return _finish(f"{host}{clean_path}{suffix}", f"https://{fetch_host}{clean_path}{suffix}", host, "generic")