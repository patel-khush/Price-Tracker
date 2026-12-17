"""Try the scraper on ONE real link. Run from backend/:  python -m tests.live_check "<product url>"
Use it sparingly: every run is a real request to the shop."""
import asyncio
import sys

from app.normalizer import canonicalize
from app.scraper import create_session, domain_health, resolve_short_url, scrape_product


async def main(url: str) -> None:
    async with create_session() as session:
        url = await resolve_short_url(session, url)      # follows amzn.in/d/... style links
        product = canonicalize(url)
        print("product_id :", product.product_id)
        print("fetching   :", product.canonical_url)
        result = await scrape_product(session, product.canonical_url)
        print(result)
        print("domain health:", domain_health())


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit('Usage: python -m tests.live_check "<product url>"')
    asyncio.run(main(sys.argv[1]))