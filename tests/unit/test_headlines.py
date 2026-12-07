"""Home page headlines: parsing and the fallback when the feed cannot be reached."""

from cbs_portal.services import headlines

SAMPLE = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item><title>First story</title><link>https://www.npr.org/a</link></item>
  <item><title></title><link>https://www.npr.org/no-title</link></item>
  <item><title>No link</title></item>
  <item><title>Unsafe link</title><link>javascript:alert(1)</link></item>
  <item><title>Second story</title><link>https://www.npr.org/b</link></item>
  <item><title>Third story</title><link>https://www.npr.org/c</link></item>
</channel></rss>"""


def test_parse_feed_keeps_only_complete_https_items():
    items = headlines.parse_feed(SAMPLE, limit=5)
    assert [h.title for h in items] == ["First story", "Second story", "Third story"]
    assert all(h.link.startswith("https://") for h in items)


def test_parse_feed_respects_limit():
    assert len(headlines.parse_feed(SAMPLE, limit=2)) == 2


def test_unreachable_feed_returns_no_headlines(monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("no network")

    monkeypatch.setattr(headlines, "_cache", None)
    monkeypatch.setattr(headlines.urllib.request, "urlopen", broken)
    assert headlines.top_headlines(5) == []
