import os
import unittest
from datetime import date, datetime
from decimal import Decimal
from unittest import mock

from app.data import ReportingData, get_now
from app.engine import price_quote


class NowTest(unittest.TestCase):
    def test_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOW", None)
            self.assertEqual(get_now().isoformat(), "2026-10-12T09:30:00-05:00")

    def test_env_override(self):
        with mock.patch.dict(os.environ, {"NOW": "2026-01-02T03:04:05-06:00"}):
            self.assertEqual(get_now().date(), date(2026, 1, 2))


class PricingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = ReportingData()
        cls.now = datetime.fromisoformat("2026-10-12T09:30:00-05:00")

    def draft(self, customer, part, qty=10, disc=0):
        return {"customer_id": customer, "proposed_discount_pct": disc,
                "lines": [{"line": 1, "part_number": part, "quantity": qty}]}

    def test_contract_price_used_when_valid(self):
        q = price_quote(self.draft("C1001", "RL143309", 10, 10), self.r, self.now)
        line = q.lines[0]
        self.assertEqual((line.price_source, line.unit_price), ("contract", Decimal("2.54")))
        self.assertEqual(line.net_total, Decimal("22.86"))   # 2.54 * 10 * 0.9
        self.assertEqual(line.flags, [])
        # contract is already below list, so effective discount exceeds the proposed 10%
        self.assertGreater(q.effective_discount, Decimal("0.10"))
        self.assertEqual(q.list_total, self.r.products["RL143309"].list_price * 10)

    def test_list_price_without_contract(self):
        q = price_quote(self.draft("C1001", "RL183810", 5, 20), self.r, self.now)
        self.assertEqual(q.lines[0].price_source, "list")
        self.assertEqual(q.effective_discount.quantize(Decimal("0.0001")), Decimal("0.2000"))

    def test_expired_contract_falls_back_and_flags(self):
        expired = next(k for k, v in self.r.contract_prices.items() if all(c.valid_to < self.now.date() for c in v))
        q = price_quote(self.draft(expired[0], expired[1], 1), self.r, self.now)
        self.assertEqual(q.lines[0].price_source, "list")
        self.assertEqual(q.lines[0].unit_price, self.r.products[expired[1]].list_price)
        self.assertIn("contract_price_expired", q.lines[0].flags)

    def test_unknown_part_flagged_and_excluded(self):
        q = price_quote(self.draft("C1001", "RL000000"), self.r, self.now)
        self.assertIn("unknown_part", q.lines[0].flags)
        self.assertEqual((q.list_total, q.net_total, q.effective_discount), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()
