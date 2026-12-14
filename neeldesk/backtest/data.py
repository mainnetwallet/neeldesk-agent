"""Public history: klines and open-interest metrics from data.binance.vision, funding from REST.

Delisted symbols keep their files there, which is what makes a point-in-time universe possible.
"""
from __future__ import annotations

import csv
import io
import logging
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from defusedxml import ElementTree

from ..domain import Candle
from ..net import guard
from ..util import TF_MS

log = logging.getLogger(__name__)
BASE = "https://data.binance.vision"
LISTING = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"


def months(start: str, end: str) -> list[str]:
    y, m = map(int, start.split("-"))
    ey, em = map(int, end.split("-"))
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _ms(value: str) -> int:
    v = int(float(value))
    return v // 1000 if v > 10 ** 14 else v  # some files use microseconds


def parse_klines(text: str) -> list[Candle]:
    out = []
    for row in csv.reader(io.StringIO(text)):
        if not row or not row[0].replace(".", "").isdigit():
            continue  # header
        out.append(Candle(_ms(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]),
                          float(row[5]), _ms(row[6]), float(row[9]) if len(row) > 9 else 0.0))
    return out  # same units as live candles (base asset)


def parse_metrics(text: str) -> list[tuple[int, float]]:
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        when = datetime.strptime(row["create_time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        out.append((int(when.timestamp() * 1000), float(row["sum_open_interest"])))
    return out


def resample(candles: list[Candle], tf: str) -> list[Candle]:
    """Higher timeframes from lower ones; only complete buckets are emitted."""
    step, out, bucket = TF_MS[tf], [], []
    size = None
    for c in candles:
        if size is None:
            size = c.close_time - c.open_time + 1
        if bucket and c.open_time // step != bucket[0].open_time // step:
            bucket = []
        bucket.append(c)
        if len(bucket) == step // size:
            start = bucket[0].open_time // step * step
            out.append(Candle(start, bucket[0].open, max(x.high for x in bucket), min(x.low for x in bucket),
                              bucket[-1].close, sum(x.volume for x in bucket), start + step - 1,
                              sum(x.taker_buy for x in bucket)))
            bucket = []
    return out


class History:
    def __init__(self, cache: Path, transport=None):
        self.cache = cache
        self.cache.mkdir(parents=True, exist_ok=True)
        self.http = httpx.Client(timeout=60, transport=transport, follow_redirects=False)

    def _get(self, url: str, params=None) -> httpx.Response:
        guard.check_public_data("GET", url)
        return self.http.get(url, params=params)

    def _csv(self, path: str) -> str | None:
        """A zipped CSV from the public data site, cached. None when the file does not exist."""
        local = self.cache / path.replace("/", "_")
        missing = local.with_suffix(".missing")
        if missing.exists():
            return None
        if not local.exists():
            resp = self._get(f"{BASE}/{path}")
            if resp.status_code == 404:
                stamp = path.rsplit("-metrics-", 1)[-1] if "-metrics-" in path else path[-11:]
                recent = datetime.now(timezone.utc).strftime("%Y-%m") in stamp
                if not recent:  # a file for the current month may still appear later
                    missing.write_text("404", encoding="utf-8")
                return None
            resp.raise_for_status()
            local.write_bytes(resp.content)
        with zipfile.ZipFile(local) as z:
            return z.read(z.namelist()[0]).decode("utf-8")

    def klines(self, symbol: str, tf: str, month: str) -> list[Candle]:
        text = self._csv(f"data/futures/um/monthly/klines/{symbol}/{tf}/{symbol}-{tf}-{month}.zip")
        return parse_klines(text) if text else []

    def open_interest(self, symbol: str, day: date) -> list[tuple[int, float]]:
        text = self._csv(f"data/futures/um/daily/metrics/{symbol}/{symbol}-metrics-{day.isoformat()}.zip")
        return parse_metrics(text) if text else []

    def open_interest_range(self, symbol: str, start_ms: int, end_ms: int) -> list[tuple[int, float]]:
        day = datetime.fromtimestamp(start_ms / 1000, timezone.utc).date()
        last = datetime.fromtimestamp(end_ms / 1000, timezone.utc).date()
        out = []
        while day <= last:
            out += self.open_interest(symbol, day)
            day += timedelta(days=1)
        return out

    def all_symbols(self) -> list[str]:
        """Every USDT symbol that ever had USD-M history, including delisted ones."""
        symbols, marker = [], ""
        while True:
            params = {"delimiter": "/", "prefix": "data/futures/um/monthly/klines/"}
            if marker:
                params["marker"] = marker
            resp = self._get(LISTING, params)
            resp.raise_for_status()
            root = ElementTree.fromstring(resp.text)
            ns = root.tag.split("}")[0] + "}" if "}" in root.tag else ""
            prefixes = [p.findtext(f"{ns}Prefix") for p in root.findall(f"{ns}CommonPrefixes")]
            symbols += [p.rstrip("/").rsplit("/", 1)[1] for p in prefixes if p]
            if root.findtext(f"{ns}IsTruncated") != "true" or not prefixes:
                break
            marker = root.findtext(f"{ns}NextMarker") or prefixes[-1]
        return sorted(s for s in symbols if s.endswith("USDT"))


async def funding_history(client, symbol: str, start_ms: int, end_ms: int) -> list[tuple[int, float]]:
    """Actual settlement timestamps and rates, so each symbol's own interval is respected."""
    out: list[tuple[int, float]] = []
    cursor = start_ms
    while cursor < end_ms:
        rows = await client.funding_history(symbol, start=cursor, limit=1000)
        if not rows:
            break
        out += [(int(r["fundingTime"]), float(r["fundingRate"])) for r in rows]
        cursor = int(rows[-1]["fundingTime"]) + 1
        if len(rows) < 1000:
            break
    return [(t, r) for t, r in out if t <= end_ms]
