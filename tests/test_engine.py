import json
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from app.data import ROOT, ReportingData
from app.engine import evaluate, load_rules, resolve_out_of_office, select_tier

NOW = datetime.fromisoformat("2026-10-12T09:30:00-05:00")
RULES = load_rules(str(ROOT / "rules.yaml"))
DRAFTS = {d["draft_id"]: d for d in json.loads((ROOT / "draft_quotes.json").read_text())["drafts"]}


def tier(discount, net):
    return select_tier(RULES, Decimal(str(discount)), Decimal(str(net)))["name"]


class TierTest(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(tier("0.15", 24999.99), "specialist_only")   # 15% is not over 15%
        self.assertEqual(tier("0.1501", 100), "regional_manager")
        self.assertEqual(tier("0.05", 25000), "regional_manager")     # net at least 25000
        self.assertEqual(tier("0.25", 100), "regional_manager")       # 25% is not over 25%
        self.assertEqual(tier("0.2501", 100), "vp")
        self.assertEqual(tier("0.30", 99999), "vp")                   # first match wins over net rule


class EvaluateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = ReportingData()

    def ev(self, draft_id):
        return evaluate(DRAFTS[draft_id], self.r, {}, RULES, NOW)

    def test_regional_manager_for_customer_region(self):
        d = self.ev("DQ-24102")             # 18% discount, West customer
        self.assertEqual((d.tier, d.required_approver_id), ("regional_manager", "U01"))

    def test_out_of_office_uses_backup(self):
        d = self.ev("DQ-24109")             # Central customer, Tom Becker is out
        self.assertEqual(d.tier, "regional_manager")
        self.assertEqual((d.original_approver_id, d.required_approver_id), ("U02", "U04"))

    def test_vp(self):
        d = self.ev("DQ-24103")             # 26.22% effective
        self.assertEqual((d.tier, d.required_approver_id), ("vp", "U05"))

    def test_specialist_only_is_the_preparer(self):
        d = self.ev("DQ-24105")
        self.assertEqual((d.tier, d.required_approver_id), ("specialist_only", "S02"))

    def test_low_confidence_lines_flagged(self):
        d = self.ev("DQ-24105")             # one line at 0.62
        self.assertTrue(d.needs_specialist)
        flagged = [l.line for l in d.quote.lines if "low_extraction_confidence" in l.flags]
        self.assertEqual(flagged, [3])
        self.assertFalse(self.ev("DQ-24101").needs_specialist)
        # 0.88 is above the threshold
        self.assertFalse(any("low_extraction_confidence" in l.flags for l in self.ev("DQ-24103").quote.lines))

    def test_backup_chain(self):
        tom = self.r.approvers["U02"]
        today = date(2026, 10, 12)
        self.assertEqual(resolve_out_of_office(tom, self.r, today).approver_id, "U04")
        self.assertIsNone(resolve_out_of_office(tom, self.r, today, follow_backup=False))
        self.assertEqual(resolve_out_of_office(tom, self.r, date(2026, 10, 17)).approver_id, "U02")


if __name__ == "__main__":
    unittest.main()
