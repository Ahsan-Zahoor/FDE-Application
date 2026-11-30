import contextlib
import io
import json
import tempfile
import re
import unittest
from pathlib import Path
from unittest import mock

import process
from app.data import ROOT, ReportingData, connect
from app.engine import load_rules
from app.service import QuoteService
from tests.test_scenarios import DeadStock
from tests.test_submit import NOW, FakeStock

DRAFTS = json.loads((ROOT / "draft_quotes.json").read_text())["drafts"]
KEYS = ["draft_id", "status", "net_total", "effective_discount_pct", "approver_id",
        "specialist_review_flags", "duplicate_of"]


def run(stock):
    svc = QuoteService(connect(":memory:"), ReportingData(), stock, load_rules(str(ROOT / "rules.yaml")), clock=lambda: NOW)
    return [process.routing_entry(svc.submit_draft(d), d) for d in DRAFTS]


class RoutingResultsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.entries = run(FakeStock())
        cls.by_id = {e["draft_id"]: e for e in cls.entries}

    def test_one_object_per_draft_in_file_order_with_exact_keys(self):
        self.assertEqual([e["draft_id"] for e in self.entries], [d["draft_id"] for d in DRAFTS])
        for e in self.entries:
            self.assertEqual(list(e), KEYS)

    def test_status_values(self):
        got = {i: e["status"] for i, e in self.by_id.items()}
        self.assertEqual(got["DQ-24101"], "specialist_only")
        self.assertEqual(got["DQ-24102"], "approver_required")
        self.assertEqual(got["DQ-24103"], "approver_required")      # VP
        self.assertEqual(got["DQ-24110"], "duplicate")

    def test_approver_is_the_one_after_the_specialist_with_backup_applied(self):
        self.assertIsNone(self.by_id["DQ-24101"]["approver_id"])    # specialist only: nobody after
        self.assertEqual(self.by_id["DQ-24106"]["approver_id"], "U04")   # Central manager U02 is out
        self.assertEqual(self.by_id["DQ-24103"]["approver_id"], "U05")

    def test_duplicate_is_null_everywhere_it_does_not_apply(self):
        dup = self.by_id["DQ-24110"]
        self.assertEqual((dup["net_total"], dup["effective_discount_pct"], dup["approver_id"], dup["specialist_review_flags"]),
                         (None, None, None, []))
        self.assertEqual(dup["duplicate_of"], "DQ-24102")
        self.assertTrue(all(e["duplicate_of"] is None for e in self.entries[:-1]))

    def test_flags_are_line_reason_pairs(self):
        self.assertEqual(self.by_id["DQ-24101"]["specialist_review_flags"], [])
        self.assertEqual(self.by_id["DQ-24105"]["specialist_review_flags"],
                         [{"line": 3, "reason": "extraction confidence 0.62"}])
        self.assertEqual(self.by_id["DQ-24107"]["specialist_review_flags"],
                         [{"line": 1, "reason": "contract price expired, list price used"}])
        self.assertEqual([f["line"] for f in self.by_id["DQ-24109"]["specialist_review_flags"]], [3])

    def test_stock_api_down_is_one_whole_quote_flag(self):
        entries = {e["draft_id"]: e for e in run(DeadStock())}
        self.assertEqual(entries["DQ-24101"]["specialist_review_flags"],
                         [{"line": None, "reason": "stock unavailable after retries"}])
        # line-specific flags still show alongside it
        self.assertEqual(entries["DQ-24105"]["specialist_review_flags"],
                         [{"line": 3, "reason": "extraction confidence 0.62"},
                          {"line": None, "reason": "stock unavailable after retries"}])
        self.assertEqual(entries["DQ-24101"]["status"], "specialist_only")   # still routed, not blocked


class WriteFileTest(unittest.TestCase):
    def test_main_writes_the_deliverable_with_two_decimal_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "outputs" / "routing_results.json"
            with mock.patch.object(process, "StockClient", lambda url: FakeStock()), \
                 mock.patch("app.data.get_now", lambda: NOW), mock.patch("app.service.get_now", lambda: NOW), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                process.main(["--db", str(Path(tmp) / "q.db"), "--out", str(out)])
            text = out.read_text()
            data = json.loads(text)
            self.assertEqual([e["draft_id"] for e in data], [d["draft_id"] for d in DRAFTS])
            self.assertIn('"net_total": 728.80,', text)
            self.assertIn('"effective_discount_pct": 26.22,', text)
            self.assertNotRegex(text, r'"(net_total|effective_discount_pct)": \d+\.\d,')


if __name__ == "__main__":
    unittest.main()
