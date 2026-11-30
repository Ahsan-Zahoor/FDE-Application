import json
import unittest
from datetime import datetime, timedelta

from app.data import ROOT, ReportingData, connect
from app.engine import load_rules
from app.service import QuoteService
from app.stock import StockCheck, StockClient

NOW = datetime.fromisoformat("2026-10-12T09:30:00-05:00")
DRAFTS = {d["draft_id"]: d for d in json.loads((ROOT / "draft_quotes.json").read_text())["drafts"]}


class FakeStock:
    """Real flag logic from StockClient, canned readings."""
    calls = 0

    def lookup(self, parts, now, max_age_hours=24):
        self.calls += 1
        return {p: StockCheck(p, "not_found", None, ["stock_not_found"]) if p == "RL120374" else StockCheck(p, "ok") for p in parts}


class SubmitTest(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.svc = QuoteService(connect(":memory:"), ReportingData(), FakeStock(), load_rules(str(ROOT / "rules.yaml")),
                                clock=lambda: self.now)

    def test_created_quote_is_routed_flagged_and_audited(self):
        r = self.svc.submit_draft(DRAFTS["DQ-24103"])
        self.assertEqual((r["outcome"], r["status"], r["tier"], r["required_approver_id"]),
                         ("created", "pending_specialist", "vp", "U05"))
        self.assertEqual(r["flags"]["lines"], {"3": ["stock_not_found"]})
        actions = [a["action"] for a in self.svc.list_audit(r["id"])]
        self.assertEqual(actions, ["quote_created", "routed_vp", "flagged_for_specialist"])

    def test_duplicate_rfq_gets_no_approval_request(self):
        first = self.svc.submit_draft(DRAFTS["DQ-24102"])
        dup = self.svc.submit_draft(DRAFTS["DQ-24110"])
        self.assertEqual((dup["outcome"], dup["status"], dup["duplicate_of"]), ("duplicate", "duplicate", first["draft_id"]))
        self.assertIsNone(dup["required_approver_id"])

    def test_duplicate_skips_stock_calls(self):
        self.svc.submit_draft(DRAFTS["DQ-24102"])
        before = self.svc.stock.calls
        self.svc.submit_draft(DRAFTS["DQ-24110"])
        self.assertEqual(self.svc.stock.calls, before)

    def test_different_lines_or_rfq_are_not_duplicates(self):
        self.svc.submit_draft(DRAFTS["DQ-24102"])
        changed = {**DRAFTS["DQ-24110"], "lines": [{**DRAFTS["DQ-24110"]["lines"][0], "quantity": 99}] + DRAFTS["DQ-24110"]["lines"][1:]}
        self.assertEqual(self.svc.submit_draft(changed)["outcome"], "created")
        other_rfq = {**DRAFTS["DQ-24110"], "draft_id": "DQ-X", "rfq_id": "RFQ-9999"}
        self.assertEqual(self.svc.submit_draft(other_rfq)["outcome"], "created")

    def test_same_lines_outside_window_is_not_a_duplicate(self):
        self.svc.submit_draft(DRAFTS["DQ-24102"])
        self.now = NOW + timedelta(hours=24, minutes=1)
        self.assertEqual(self.svc.submit_draft(DRAFTS["DQ-24110"])["outcome"], "created")

    def test_resubmitting_a_draft_id_is_a_noop(self):
        self.svc.submit_draft(DRAFTS["DQ-24101"])
        self.assertEqual(self.svc.submit_draft(DRAFTS["DQ-24101"])["outcome"], "already_processed")
        self.assertEqual(len(self.svc.list_quotes()), 1)

    def test_stale_export_flags_every_quote(self):
        self.now = NOW + timedelta(hours=10)    # export is then 41.5h old
        r = self.svc.submit_draft(DRAFTS["DQ-24101"])
        self.assertIn("reporting_export_stale", r["flags"]["quote"])
        self.assertTrue(r["needs_specialist"])


if __name__ == "__main__":
    unittest.main()
