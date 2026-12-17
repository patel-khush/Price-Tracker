"""Offline checks for Stage 2. Run from the backend/ folder:  python -m tests.test_stage2"""
import asyncio

from app.normalizer import InvalidProductURL, canonicalize, domain_of
from app.scraper import (PriceNotFoundError, extract, get_guard, looks_like_captcha,
                         parse_price)


def check(name, condition):
    print(("PASS  " if condition else "FAIL  ") + name)
    if not condition:
        raise SystemExit(1)


def raises(fn, exc):
    try:
        fn()
    except exc:
        return True
    return False


# ---- normalizer ----
a = canonicalize("https://www.amazon.in/Some-Phone-Title/dp/B0ABCDE123/ref=sr_1_3?qid=1&tag=x&utm_source=a")
b = canonicalize("amazon.in/dp/b0abcde123?psc=1")
check("amazon links collapse to same id", a.product_id == b.product_id)
check("amazon canonical url", a.canonical_url == "https://www.amazon.in/dp/B0ABCDE123")
f1 = canonicalize("https://www.flipkart.com/apple-iphone-15/p/itm6c7bd4b8c1234?pid=MOBGTAGPAQNVFZZY&lid=LSTx&otracker=search")
f2 = canonicalize("https://www.flipkart.com/other-slug/p/itm6c7bd4b8c1234?pid=MOBGTAGPAQNVFZZY")
check("flipkart same product, different slug -> same id", f1.product_id == f2.product_id)
check("flipkart keeps pid, drops tracking", f1.canonical_url.endswith("?pid=MOBGTAGPAQNVFZZY") and "lid" not in f1.canonical_url)
check("myntra", canonicalize("https://www.myntra.com/tshirts/nike/nike-tee/12345678/buy?utm_x=1").domain == "myntra.com")
check("croma", canonicalize("https://www.croma.com/some-tv/p/270123?foo=1").canonical_url == "https://www.croma.com/some-tv/p/270123")
check("ajio", canonicalize("https://www.ajio.com/some-shirt/p/469123456_blue").store == "ajio")
g1 = canonicalize("https://shop.example.com/item/42/?utm_medium=x&color=red&ref=abc")
g2 = canonicalize("https://shop.example.com/item/42?color=red")
check("generic strips tracking", g1.product_id == g2.product_id and "utm" not in g1.canonical_url)
check("reject localhost", raises(lambda: canonicalize("http://localhost/admin"), InvalidProductURL))
check("reject IP", raises(lambda: canonicalize("http://169.254.169.254/latest/meta-data"), InvalidProductURL))
check("reject ftp", raises(lambda: canonicalize("ftp://example.com/x"), InvalidProductURL))
check("reject homepage", raises(lambda: canonicalize("https://example.com/"), InvalidProductURL))
check("reject evil lookalike is generic, not amazon", canonicalize("https://evilamazon.in/p/1").store == "generic")
check("domain_of", domain_of("https://www.amazon.in/dp/X") == "amazon.in")

# ---- price parsing ----
check("indian grouping", parse_price("₹1,29,999.00") == 129999.0)
check("plain", parse_price("1299") == 1299.0)
check("usd", parse_price("$1,299.99") == 1299.99)
check("decimal comma", parse_price("12,50") == 12.5)
check("trailing dot", parse_price("1,29,999.") == 129999.0)
check("zero rejected", parse_price("0.0") is None and parse_price(0) is None)
check("nan rejected", parse_price(float("nan")) is None and parse_price("NaN") is None)
check("no number", parse_price("Free") is None)

# ---- extraction ----
LD = """<html><head><title>x</title><script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"Product","name":"Phone X","image":["/img/a.jpg"],
"offers":{"@type":"Offer","price":"49999.00","priceCurrency":"INR","availability":"https://schema.org/InStock"}}]}
</script></head><body></body></html>"""
r = extract(LD, "https://shop.example.com/p", "shop.example.com")
check("tier1 json-ld", (r.price, r.currency, r.in_stock, r.source_tier) == (49999.0, "INR", True, 1))
check("tier1 image made absolute", r.image_url == "https://shop.example.com/img/a.jpg")

AMZ = """<html><body><span id="productTitle"> Cool Phone </span>
<div id="corePriceDisplay_desktop_feature_div"><span class="a-price"><span class="a-offscreen">₹1,29,999.00</span></span></div>
<img id="landingImage" src="https://m.media/x.jpg"></body></html>"""
r = extract(AMZ, "https://www.amazon.in/dp/B0ABCDE123", "amazon.in")
check("tier2 amazon", (r.price, r.title, r.source_tier) == (129999.0, "Cool Phone", 2))

AMZ_OOS = """<html><body><span id="productTitle">Gone</span><div id="availability"> Currently unavailable. </div></body></html>"""
r = extract(AMZ_OOS, "https://www.amazon.in/dp/B0ABCDE123", "amazon.in")
check("amazon out of stock, no price", r.price is None and r.in_stock is False)

FK = '<html><body><span class="VU-ZEz">Flip Phone</span><div class="Nx9bqj CxhGGd">₹54,999</div></body></html>'
r = extract(FK, "https://www.flipkart.com/x/p/itm1", "flipkart.com")
check("tier2 flipkart", (r.price, r.title) == (54999.0, "Flip Phone"))

OG = '<html><head><meta property="og:title" content="Shoe"><meta property="product:price:amount" content="2,499.00"><meta property="product:price:currency" content="INR"></head></html>'
r = extract(OG, "https://shop.example.com/s", "shop.example.com")
check("tier2 opengraph", (r.price, r.title, r.currency) == (2499.0, "Shoe", "INR"))

RX = '<html><body><span class="mrp-price">₹999</span><div class="product-price">Now ₹499 only</div></body></html>'
r = extract(RX, "https://shop.example.com/s", "shop.example.com")
check("tier3 regex skips mrp", (r.price, r.source_tier) == (499.0, 3))

check("no price raises", raises(lambda: extract("<html><body>hi</body></html>", "u", "d.com"), PriceNotFoundError))

# ---- captcha + circuit breaker ----
check("captcha detected", looks_like_captcha("<html>Enter the characters you see below</html>"))
check("normal page not captcha", not looks_like_captcha("<html>" + "x" * 50000 + " recaptcha </html>"))
guard = get_guard("test.example")
guard.trip("HTTP 429")
check("breaker pauses ~120s", 119 < guard.paused_for() <= 120 and guard.consecutive_failures == 1)
print("\nAll Stage 2 checks passed.")