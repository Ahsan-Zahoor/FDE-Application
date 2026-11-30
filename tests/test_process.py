import json
import re
import unittest

from app.data import ROOT, ReportingData, connect
from app.engine import load_rules
from app.service import QuoteService
from process import dumps, render
from tests.test_submit import NOW, FakeStock

ORDER = [d["draft_id"] for d in json.loads((ROOT / "draft_quotes.json").read_text())["drafts"]]


class OutputTest(unittest.TestCase):
    def setUp(self):
        svc = QuoteService(connect(":memory:"), ReportingData(), FakeStock(), load_rules(str(ROOT / "rules.yaml")),
                           clock=lambda: NOW)
        drafts = json.loads((ROOT / "draft_quotes.json").read_text())["drafts"]
        self.first = [dumps(render(svc.submit_draft(d))) for d in drafts]
        self.again = [dumps(render(svc.submit_draft(d))) for d in drafts]

    def test_order_matches_draft_file(self):
        self.assertEqual([json.loads(l)["draft_id"] for l in self.first], ORDER)

    def test_money_has_two_decimals_and_is_a_number(self):
        for line in self.first:
            for k in ("list_total", "net_total", "effective_discount_pct"):
                v = json.loads(line)[k]
                if v is not None:
                    self.assertRegex(line, r'"%s": -?\d+\.\d\d[,}]' % k)
                    self.assertIsInstance(v, float)

    def test_null_where_not_applicable_and_flags_always_present(self):
        dup = json.loads(self.first[-1])
        for k in ("tier", "required_approver_id", "needs_specialist", "list_total", "net_total", "effective_discount_pct"):
            self.assertIsNone(dup[k], k)
        self.assertEqual(dup["duplicate_of"], "DQ-24102")
        created = json.loads(self.first[0])
        self.assertIsNone(created["duplicate_of"])
        for line in self.first:
            self.assertEqual(set(json.loads(line)["flags"]), {"quote", "lines"})

    def test_rerun_only_changes_outcome(self):
        for a, b in zip(self.first, self.again):
            a, b = json.loads(a), json.loads(b)
            self.assertEqual(b.pop("outcome"), "already_processed")
            a.pop("outcome")
            self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
