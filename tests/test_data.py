import sqlite3
import unittest
from datetime import date
from decimal import Decimal

from app.data import ReportingData, connect


class ReportingDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = ReportingData()

    def test_loads_all_tables(self):
        d = self.data
        self.assertTrue(d.products and d.customers and d.contract_prices and d.approvers)
        self.assertEqual(d.exported_at.isoformat(), "2026-10-11T02:00:00-05:00")

    def test_customer_region_and_contract_lookup(self):
        c = self.data.customers["C1001"]
        self.assertEqual(c.region, "Central")
        prices = self.data.contract_prices_for("C1001", "RL143309")
        self.assertEqual(prices[0].contract_price, Decimal("2.54"))
        self.assertTrue(prices[0].is_valid_on(date(2026, 10, 12)))

    def test_approver_out_of_office(self):
        tom = self.data.approvers["U02"]
        self.assertTrue(tom.is_out_on(date(2026, 10, 12)))
        self.assertEqual(tom.backup_approver_id, "U04")


class ServiceDbTest(unittest.TestCase):
    def test_schema_and_append_only_audit(self):
        db = connect(":memory:")
        db.execute(
            "INSERT INTO quotes (draft_id, rfq_id, customer_id, lines_fingerprint, received_at, draft_json) "
            "VALUES ('DQ-1','RFQ-1','C1001','abc','2026-10-12T08:00:00-05:00','{}')"
        )
        db.execute("INSERT INTO audit (quote_id, at, actor, action) VALUES (1,'2026-10-12T09:30:00-05:00','system','received')")
        with self.assertRaises(sqlite3.DatabaseError):
            db.execute("UPDATE audit SET actor='x'")
        with self.assertRaises(sqlite3.DatabaseError):
            db.execute("DELETE FROM audit")


if __name__ == "__main__":
    unittest.main()
