# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx"]
# ///
"""Crawl the results site from its front page, following every same-site link and image, and
list every response that isn't 200 or took over 5 s. Exits 1 if any wasn't 200 (slow pages are
listed but don't fail it: 16 requests at a time slow the MacBook's pages to about 5 s, against
0.3 s alone, when it was the tester). Run it after a deploy:

    uv run scripts/check_site.py https://qa-results.espotek.com

The site is served from the tester, so the crawl keeps at most 16 requests in flight
(15,500 URLs in about 80 s on 2026-11-28)."""

import asyncio
import sys
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx

CONCURRENCY = 16
SLOW_S = 5.0


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.links += [v for k, v in attrs if k in ("href", "src") and v]


async def crawl(base: str) -> list[tuple[int | str, str, str, float]]:
    host = urlparse(base).netloc
    queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
    seen: set[str] = set()
    for path in ("/", "/robots.txt", "/healthz", "/agents", "/api/runs", "/api/runs/latest"):
        seen.add(base + path)
        queue.put_nowait((base + path, "(start)"))
    bad: list[tuple[int | str, str, str, float]] = []
    fetched = 0
    t0 = time.monotonic()

    async def worker(client: httpx.AsyncClient):
        nonlocal fetched
        while True:
            url, referrer = await queue.get()
            t = time.monotonic()
            body = ""
            try:
                r = await client.get(url)
                status: int | str = r.status_code
                if r.headers["content-type"].startswith("text/html"):
                    body = r.text
            except httpx.HTTPError as e:
                status = type(e).__name__
            took = time.monotonic() - t
            fetched += 1
            if status != 200 or took > SLOW_S:
                bad.append((status, url, referrer, took))
            if body:
                parser = Links()
                parser.feed(body)
                for link in parser.links:
                    full = urljoin(url, link).split("#")[0]
                    if urlparse(full).netloc == host and full not in seen:
                        seen.add(full)
                        queue.put_nowait((full, url))
            if fetched % 1000 == 0:
                print(f"[{time.monotonic() - t0:6.1f}s] {fetched} fetched, {queue.qsize()} queued, "
                      f"{len(bad)} bad", flush=True)
            queue.task_done()

    async with httpx.AsyncClient(timeout=60) as client:
        workers = [asyncio.create_task(worker(client)) for _ in range(CONCURRENCY)]
        joined = asyncio.create_task(queue.join())
        # a worker that raised would otherwise leave the queue unfinished and the crawl hanging
        await asyncio.wait([joined, *workers], return_when=asyncio.FIRST_COMPLETED)
        for w in workers:
            if w.done():
                w.result()  # re-raises the worker's error
            w.cancel()
    print(f"[{time.monotonic() - t0:6.1f}s] done: {fetched} fetched, {len(bad)} bad or slow", flush=True)
    return bad


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    bad = asyncio.run(crawl(sys.argv[1].rstrip("/")))
    for status, url, referrer, took in sorted(bad, key=lambda b: (str(b[0]), b[1])):
        print(f"{status}\t{took:5.1f}s\t{url}\t<- {referrer}")
    return 1 if any(status != 200 for status, *_ in bad) else 0


if __name__ == "__main__":
    sys.exit(main())
