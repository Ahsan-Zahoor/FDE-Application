"""Client for the read-only Ridgeline stock API (see stock_api.md).

Reliability contract: every request gets up to 4 attempts with a 2 s timeout and exponential
backoff. If they are all used up the parts come back as "unavailable". We never fall back to a
guessed or cached quantity, and the specialist is told stock could not be confirmed.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional

OK = "ok"
NOT_FOUND = "not_found"
UNAVAILABLE = "unavailable"

# Flags the engine routes to a specialist (rules 9 and 10).
FLAG_UNAVAILABLE = "stock_unavailable"
FLAG_NOT_FOUND = "stock_not_found"
FLAG_OUT_OF_STOCK = "out_of_stock_everywhere"
FLAG_STALE = "stock_stale"


@dataclass(frozen=True)
class StockReading:
    part_number: str
    warehouses: Dict[str, int]
    as_of: datetime

    @property
    def total(self) -> int:
        return sum(self.warehouses.values())


@dataclass
class StockCheck:
    """Outcome for one part. `reading` is set only when status is "ok"."""
    part_number: str
    status: str
    reading: Optional[StockReading] = None
    flags: List[str] = field(default_factory=list)


class StockUnavailable(Exception):
    """All attempts failed (or the API gave an unusable answer)."""


class StockClient:
    MAX_BATCH = 50

    def __init__(
        self,
        base_url: str = "http://localhost:8080",
        attempts: int = 4,
        timeout: float = 2.0,
        backoff_base: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        opener: Callable = urllib.request.urlopen,
    ):
        self.base_url = base_url.rstrip("/")
        self.attempts = attempts
        self.timeout = timeout
        self.backoff_base = backoff_base   # delays: base, 2*base, 4*base, ...
        self._sleep = sleep
        self._open = opener

    def _get(self, path: str) -> dict:
        """GET and decode JSON, retrying transient failures. 404 bodies are returned as-is.

        Retried: 503, network errors, timeouts. The wait is the exponential backoff, or the
        server's retry_after_seconds if that is longer. Other HTTP errors fail immediately.
        """
        url = self.base_url + path
        last: Exception = StockUnavailable(url)
        for attempt in range(self.attempts):
            wait = self.backoff_base * (2 ** attempt)
            try:
                with self._open(url, timeout=self.timeout) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                try:
                    body = json.load(e)
                except ValueError:
                    body = {}
                if e.code == 404:
                    return body
                last = e
                if e.code != 503:
                    break
                wait = max(wait, float(body.get("retry_after_seconds", 0)))
            except (urllib.error.URLError, OSError, ValueError) as e:  # includes timeouts, bad JSON
                last = e
            if attempt < self.attempts - 1:
                self._sleep(wait)
        raise StockUnavailable(f"{url}: {last}")

    @staticmethod
    def _reading(item: dict) -> StockReading:
        return StockReading(item["part_number"], item["warehouses"], datetime.fromisoformat(item["as_of"]))

    def lookup(self, part_numbers: Iterable[str], now: datetime, max_age_hours: float = 24) -> Dict[str, StockCheck]:
        """Check every part and return a StockCheck for each one, never raising on API trouble.

        Flags: stock_not_found, stock_unavailable, out_of_stock_everywhere (total 0 across all
        warehouses), stock_stale (reading older than max_age_hours).
        """
        pns = list(dict.fromkeys(part_numbers))
        results: Dict[str, StockCheck] = {}
        for i in range(0, len(pns), self.MAX_BATCH):
            chunk = pns[i:i + self.MAX_BATCH]
            query = urllib.parse.urlencode({"part_numbers": ",".join(chunk)}, safe=",")
            try:
                body = self._get("/v1/stock?" + query)
                readings = {r.part_number: r for r in map(self._reading, body["items"])}
                missing = set(body["not_found"])
            except (StockUnavailable, KeyError, ValueError, TypeError):
                for pn in chunk:
                    results[pn] = StockCheck(pn, UNAVAILABLE, None, [FLAG_UNAVAILABLE])
                continue
            for pn in chunk:
                if pn in readings:
                    results[pn] = self._check(readings[pn], now, max_age_hours)
                elif pn in missing:
                    results[pn] = StockCheck(pn, NOT_FOUND, None, [FLAG_NOT_FOUND])
                else:  # API said nothing about this part: do not assume anything
                    results[pn] = StockCheck(pn, UNAVAILABLE, None, [FLAG_UNAVAILABLE])
        return results

    @staticmethod
    def _check(reading: StockReading, now: datetime, max_age_hours: float) -> StockCheck:
        flags = []
        if reading.total <= 0:
            flags.append(FLAG_OUT_OF_STOCK)
        if now - reading.as_of > timedelta(hours=max_age_hours):
            flags.append(FLAG_STALE)
        return StockCheck(reading.part_number, OK, reading, flags)
