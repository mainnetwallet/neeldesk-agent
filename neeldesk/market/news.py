"""News from an RSS list or a JSON API. External text is information, never an instruction."""
from __future__ import annotations

import logging
from email.utils import parsedate_to_datetime

import httpx
from defusedxml import ElementTree

from ..config import Settings
from ..util import iso, now_ms, parse_iso

log = logging.getLogger(__name__)
ATOM = "{http://www.w3.org/2005/Atom}"


class NewsUnavailable(Exception):
    """A provider is configured but failing: no new plan may be made."""


def parse_feed(text: str, source: str) -> list[dict]:
    root = ElementTree.fromstring(text)
    items = []
    for node in list(root.iter("item")) + list(root.iter(f"{ATOM}entry")):
        title = node.findtext("title") or node.findtext(f"{ATOM}title") or ""
        when = node.findtext("pubDate") or node.findtext(f"{ATOM}updated") or ""
        try:
            ts = int(parsedate_to_datetime(when).timestamp() * 1000) if "," in when else parse_iso(when)
        except (ValueError, TypeError):
            continue
        items.append({"title": " ".join(title.split())[:300], "source": source, "time": iso(ts), "ts": ts})
    return items


class NewsProvider:
    def __init__(self, settings: Settings, transport=None):
        self.s = settings
        self.transport = transport
        self._cache: tuple[int, list[dict]] = (0, [])

    @property
    def configured(self) -> bool:
        if self.s.news_provider == "rss":
            return bool(self.s.news_rss_urls.strip())
        return self.s.news_provider == "api" and bool(self.s.news_api_url)

    async def latest(self, max_age_ms: int = 24 * 3_600_000, limit: int = 25) -> list[dict] | None:
        """None when no provider is configured; raises NewsUnavailable when it is failing."""
        if not self.configured:
            return None
        fetched, items = self._cache
        if now_ms() - fetched > 120_000:
            items = await self._fetch()
            self._cache = (now_ms(), items)
        recent = [i for i in items if now_ms() - i["ts"] <= max_age_ms]
        return sorted(recent, key=lambda i: i["ts"], reverse=True)[:limit]

    async def _fetch(self) -> list[dict]:
        items, errors = [], 0
        async with httpx.AsyncClient(timeout=15, follow_redirects=True, transport=self.transport) as http:
            if self.s.news_provider == "rss":
                urls = [u.strip() for u in self.s.news_rss_urls.split(",") if u.strip()]
                for url in urls:
                    try:
                        resp = await http.get(url)
                        resp.raise_for_status()
                        items += parse_feed(resp.text[:2_000_000], httpx.URL(url).host)
                    except Exception as exc:
                        errors += 1
                        log.warning("news feed %s failed: %s", httpx.URL(url).host, type(exc).__name__)
                if errors:
                    raise NewsUnavailable(f"{errors} of {len(urls)} news feeds failing")
            else:
                try:
                    headers = {"Authorization": f"Bearer {self.s.news_api_key}"} if self.s.news_api_key else {}
                    resp = await http.get(self.s.news_api_url, headers=headers)
                    resp.raise_for_status()
                    for row in resp.json()["results"]:
                        ts = parse_iso(row["published_at"])
                        items.append({"title": str(row["title"])[:300], "source": str(row.get("source", "api")),
                                      "time": iso(ts), "ts": ts})
                except Exception as exc:
                    raise NewsUnavailable(f"news API failing: {type(exc).__name__}") from None
        return items
