"""End-to-end policy scenarios through QuoteService.submit_draft (and the API for roles).

Part RL109116 lists at exactly 20.00 and none of the customers used here has a contract price
for it, so totals and discounts come out as round numbers and the boundaries are exact.
"""
import urllib.error
import unittest
from datetime import datetime, timedelta
from itertools import count

from fastapi.testclient import TestClient

from app.api import create_app
from app.data import ROOT, ReportingData, connect
from app.engine import load_rules
from app.service import QuoteService
from app.stock import StockClient
from tests.test_submit import NOW, FakeStock

PART = "RL109116"
WEST, CENTRAL = "C1002", "C1004"     # Priya Nair (U01) / Tom Becker (U02, out Oct 12-16)
_ids = count(1)


def draft(customer=WEST, qty=5, discount=0, prepared_by="S01", rfq=None):
    n = next(_ids)
    return {"draft_id": f"DQ-T{n}", "rfq_id": rfq or f"RFQ-T{n}", "customer_id": customer, "prepared_by": prepared_by,
            "proposed_discount_pct": discount,
            "lines": [{"line": 1, "part_number": PART, "quantity": qty, "unit": "EA", "extraction_confidence": 0.99}]}


class ScenarioBase(unittest.TestCase):
    make_stock = FakeStock   # a fresh stock client per test

    def setUp(self):
        self.now = NOW
        self.svc = QuoteService(connect(":memory:", check_same_thread=False), ReportingData(),
                                self.make_stock(), load_rules(str(ROOT / "rules.yaml")),
                                clock=lambda: self.now)

    def submit(self, **kw):
        return self.svc.submit_draft(draft(**kw))

    def route(self, **kw):
        r = self.submit(**kw)
        return r["tier"], r["required_approver_id"]


class TierTest(ScenarioBase):
    def test_specialist_only(self):
        self.assertEqual(self.route(discount=5, prepared_by="S02"), ("specialist_only", "S02"))

    def test_regional_manager_for_the_customers_region(self):
        self.assertEqual(self.route(customer=WEST, discount=18), ("regional_manager", "U01"))

    def test_vp(self):
        self.assertEqual(self.route(discount=30), ("vp", "U05"))


class BackupApproverTest(ScenarioBase):
    def test_central_manager_out_routes_to_backup(self):
        r = self.submit(customer=CENTRAL, discount=18)
        self.assertEqual((r["tier"], r["required_approver_id"]), ("regional_manager", "U04"))   # U02 -> U04
        routed = [a for a in self.svc.list_audit(r["id"]) if a["action"] == "routed_regional_manager"][0]
        self.assertEqual((routed["before"], routed["after"]), ("U02", "U04"))     # the reroute is audited

    def test_central_manager_back_in_office(self):
        self.now = datetime.fromisoformat("2026-10-17T09:30:00-05:00")
        self.assertEqual(self.route(customer=CENTRAL, discount=18), ("regional_manager", "U02"))


class BoundaryTest(ScenarioBase):
    """qty 5 x 20.00 = 100.00 list, so a whole-percent discount gives an exact effective discount."""

    def test_exactly_15_percent_is_specialist_only(self):
        r = self.submit(discount=15)
        self.assertEqual(float(r["effective_discount"]), 0.15)
        self.assertEqual(r["tier"], "specialist_only")

    def test_just_over_15_percent_is_manager(self):
        self.assertEqual(self.route(discount="15.01")[0], "regional_manager")

    def test_exactly_25_percent_is_manager(self):
        r = self.submit(discount=25)
        self.assertEqual(float(r["effective_discount"]), 0.25)
        self.assertEqual(r["tier"], "regional_manager")

    def test_just_over_25_percent_is_vp(self):
        self.assertEqual(self.route(discount="25.01")[0], "vp")

    def test_net_total_exactly_25000_is_manager_just_under_is_not(self):
        self.assertEqual(self.route(qty=1250)[0], "regional_manager")   # net 25,000.00 at 0% discount
        self.assertEqual(self.route(qty=1249)[0], "specialist_only")    # net 24,980.00


class DuplicateTest(ScenarioBase):
    def test_same_rfq_and_lines_within_24h(self):
        first = self.submit(rfq="RFQ-D")
        calls = self.svc.stock.calls
        dup = self.submit(rfq="RFQ-D")
        self.assertEqual((dup["status"], dup["duplicate_of"], dup["required_approver_id"]),
                         ("duplicate", first["draft_id"], None))
        self.assertEqual(self.svc.stock.calls, calls)                    # no stock calls
        self.now += timedelta(hours=24, minutes=1)
        self.assertEqual(self.submit(rfq="RFQ-D")["outcome"], "created")  # window has passed


class DeadStock(StockClient):
    """The real client and retry logic, with an API that never answers."""
    def __init__(self):
        self.opened = 0

        def down(url, timeout):
            self.opened += 1
            raise urllib.error.URLError("connection refused")

        super().__init__(attempts=4, timeout=2.0, sleep=lambda s: None, opener=down)


class StockDownTest(ScenarioBase):
    make_stock = DeadStock

    def test_quote_is_flagged_not_blocked(self):
        r = self.submit(discount=5)
        self.assertEqual((r["outcome"], r["status"]), ("created", "pending_specialist"))
        self.assertEqual(r["flags"]["lines"], {"1": ["stock_unavailable"]})
        self.assertTrue(r["needs_specialist"])
        self.assertEqual(r["required_approver_id"], "S01")                # still routed and priced
        self.assertEqual(r["net_total"], 95.0)
        self.assertEqual(self.svc.stock.opened, 4)                        # 4 attempts, then gave up

    def test_no_stock_reading_is_guessed(self):
        r = self.submit()
        self.assertNotIn("out_of_stock_everywhere", r["flags"]["lines"]["1"])
        self.assertNotIn("stock_stale", r["flags"]["lines"]["1"])


class RolesThroughApiTest(ScenarioBase):
    def setUp(self):
        super().setUp()
        self.c = TestClient(create_app(self.svc))

    def act(self, qid, action, user):
        return self.c.post(f"/quotes/{qid}/{action}", headers={"X-User-Id": user}).status_code

    def test_backup_approver_is_the_only_one_who_can_approve(self):
        qid = self.submit(customer=CENTRAL, discount=18)["id"]            # routed to U04 (Tom is out)
        self.assertEqual(self.act(qid, "approve", "U04"), 403)            # specialist hasn't signed yet
        self.assertEqual(self.act(qid, "approve", "S03"), 200)            # any specialist signs first
        for not_routed in ("U02", "U05", "S03"):                          # not even Tom, the original manager
            self.assertEqual(self.act(qid, "approve", not_routed), 403, not_routed)
        self.assertEqual(self.act(qid, "approve", "U04"), 200)
        self.assertEqual(self.svc.list_quotes("approved")[0]["id"], qid)

    def test_vp_quote_cannot_be_approved_by_a_manager(self):
        qid = self.submit(discount=30)["id"]
        self.act(qid, "approve", "S01")
        self.assertEqual(self.act(qid, "approve", "U01"), 403)
        self.assertEqual(self.act(qid, "approve", "U05"), 200)

    def test_unknown_or_missing_user(self):
        qid = self.submit()["id"]
        self.assertEqual(self.c.post(f"/quotes/{qid}/approve").status_code, 401)
        self.assertEqual(self.act(qid, "approve", "ghost"), 401)


if __name__ == "__main__":
    unittest.main()
