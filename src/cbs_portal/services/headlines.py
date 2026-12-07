"""Top US headlines for the home page, from NPR's national news feed.

The feed is fetched by the server, cached for 15 minutes, and never blocks the page: if the feed
cannot be reached, the home page simply shows no headlines.
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass

logger = logging.getLogger(__name__)

FEED_URL = "https://feeds.npr.org/1003/rss.xml"
SOURCE_NAME = "NPR"
CACHE_SECONDS = 15 * 60
TIMEOUT_SECONDS = 5

_lock = threading.Lock()
_cache: tuple[float, list[Headline]] | None = None


@dataclass(frozen=True)
class Headline:
    title: str
    link: str


def parse_feed(xml_bytes: bytes, limit: int = 5) -> list[Headline]:
    """Return the first `limit` items of an RSS document, skipping items without a title or link."""
    root = ET.fromstring(xml_bytes)
    headlines: list[Headline] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if title and link.startswith("https://"):
            headlines.append(Headline(title=title, link=link))
        if len(headlines) == limit:
            break
    return headlines


def top_headlines(limit: int = 5) -> list[Headline]:
    """Cached headlines. Returns an empty list if the feed is unavailable."""
    global _cache
    now = time.monotonic()
    with _lock:
        if _cache is not None and now - _cache[0] < CACHE_SECONDS:
            return _cache[1][:limit]
    try:
        request = urllib.request.Request(FEED_URL, headers={"User-Agent": "CBS-Portal/1.0"})
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            headlines = parse_feed(response.read(), limit=limit)
    except Exception:  # network or XML problems must never break the home page
        logger.warning("Could not load headlines from %s", FEED_URL, exc_info=True)
        headlines = []
    if headlines:
        with _lock:
            _cache = (time.monotonic(), headlines)
    return headlines[:limit]
