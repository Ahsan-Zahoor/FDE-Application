import io
import json
import unittest
import urllib.error
from datetime import datetime

from app.stock import (FLAG_NOT_FOUND, FLAG_OUT_OF_STOCK, FLAG_STALE, FLAG_UNAVAILABLE, NOT_FOUND, OK,
                       UNAVAILABLE, StockClient)

NOW = datetime.fromisoformat("2026-10-12T09:30:00-05:00")


class Resp:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def __enter__(self):
        return io.BytesIO(self.body)

    def __exit__(self, *a):
        pass


def http_error(code, body):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(json.dumps(body).encode()))


class FakeAPI:
    """Plays back a script of responses/exceptions and records calls."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return Resp(step)


def item(pn, dal=5, phx=0, atl=0, as_of="2026-10-12T08:00:00-05:00"):
    return {"part_number": pn, "warehouses": {"DAL": dal, "PHX": phx, "ATL": atl}, "as_of": as_of}


def client(script, **kw):
    api, sleeps = FakeAPI(script), []
    return StockClient(opener=api, sleep=sleeps.append, **kw), api, sleeps


class StockClientTest(unittest.TestCase):
    def test_flags(self):
        c, api, _ = client([{
            "items": [item("A"), item("B", dal=0), item("C", as_of="2026-10-11T09:29:00-05:00"),
                      item("D", as_of="2026-10-11T09:30:00-05:00")],
            "not_found": ["E"],
        }])
        r = c.lookup(["A", "B", "C", "D", "E"], NOW)
        self.assertEqual((r["A"].status, r["A"].flags), (OK, []))
        self.assertEqual(r["B"].flags, [FLAG_OUT_OF_STOCK])
        self.assertEqual(r["C"].flags, [FLAG_STALE])      # 24h01m old
        self.assertEqual(r["D"].flags, [])                # exactly 24h is not older than 24h
        self.assertEqual((r["E"].status, r["E"].flags), (NOT_FOUND, [FLAG_NOT_FOUND]))
        self.assertEqual(api.calls[0][1], 2.0)            # 2 s timeout

    def test_retries_503_with_exponential_backoff_then_succeeds(self):
        busy = http_error(503, {"error": "service_unavailable"})
        c, api, sleeps = client([busy, busy, {"items": [item("A")], "not_found": []}])
        self.assertEqual(c.lookup(["A"], NOW)["A"].status, OK)
        self.assertEqual(len(api.calls), 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_exhaustion_returns_unavailable_after_4_attempts(self):
        busy = http_error(503, {"error": "service_unavailable"})
        c, api, sleeps = client([busy] * 4)
        r = c.lookup(["A", "B"], NOW)
        self.assertEqual(len(api.calls), 4)
        self.assertEqual(sleeps, [0.5, 1.0, 2.0])         # no sleep after the last attempt
        for pn in "AB":
            self.assertEqual((r[pn].status, r[pn].reading, r[pn].flags), (UNAVAILABLE, None, [FLAG_UNAVAILABLE]))

    def test_retry_after_is_a_floor_for_the_wait(self):
        busy = http_error(503, {"retry_after_seconds": 2})
        c, _, sleeps = client([busy, {"items": [item("A")], "not_found": []}])
        c.lookup(["A"], NOW)
        self.assertEqual(sleeps, [2.0])

    def test_timeouts_are_retried(self):
        c, api, _ = client([TimeoutError()] * 3 + [{"items": [item("A")], "not_found": []}])
        self.assertEqual(c.lookup(["A"], NOW)["A"].status, OK)
        self.assertEqual(len(api.calls), 4)

    def test_part_missing_from_response_is_unavailable_not_guessed(self):
        c, _, _ = client([{"items": [], "not_found": []}])
        self.assertEqual(c.lookup(["A"], NOW)["A"].status, UNAVAILABLE)

    def test_non_retryable_error_fails_fast(self):
        c, api, _ = client([http_error(400, {"error": "bad"})])
        self.assertEqual(c.lookup(["A"], NOW)["A"].status, UNAVAILABLE)
        self.assertEqual(len(api.calls), 1)

    def test_batches_of_50_fail_independently(self):
        pns = ["P%03d" % i for i in range(60)]
        busy = http_error(503, {})
        c, _, _ = client([{"items": [item(p) for p in pns[:50]], "not_found": []}] + [busy] * 4)
        r = c.lookup(pns, NOW)
        self.assertEqual({r[p].status for p in pns[:50]}, {OK})
        self.assertEqual({r[p].status for p in pns[50:]}, {UNAVAILABLE})


if __name__ == "__main__":
    unittest.main()
