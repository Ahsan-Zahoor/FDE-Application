import json
import sqlite3
import unittest
from datetime import datetime

from app.data import ReportingData, connect
from app.service import QuoteService

T0 = datetime.fromisoformat("2026-10-12T09:30:00-05:00")
T1 = datetime.fromisoformat("2026-10-12T10:15:00-05:00")
DRAFT = {"draft_id": "DQ-1", "rfq_id": "RFQ-1", "customer_id": "C1001",
         "lines": [{"line": 1, "part_number": "RL143309", "quantity": 4}]}


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.times = [T0, T1, T1, T1]  # one clock read per operation
        self.svc = QuoteService(connect(":memory:"), ReportingData(), None, {}, clock=lambda: self.times.pop(0))
        self.qid = self.svc.create_quote(DRAFT, actor="system")

    def rows(self):
        return [dict(r) for r in self.svc.db.execute("SELECT * FROM audit ORDER BY id")]

    def test_creation_is_audited(self):
        (r,) = self.rows()
        self.assertEqual((r["actor"], r["at"], r["field"], r["before"], r["after"]),
                         ("system", T0.isoformat(), "status", None, json.dumps("pending_specialist")))

    def test_status_change_records_who_when_before_after(self):
        self.svc.change_status(self.qid, "pending_approval", actor="S01")
        r = self.rows()[-1]
        self.assertEqual((r["quote_id"], r["actor"], r["at"], r["action"]), (self.qid, "S01", T1.isoformat(), "status_change"))
        self.assertEqual((json.loads(r["before"]), json.loads(r["after"])), ("pending_specialist", "pending_approval"))
        status = self.svc.db.execute("SELECT status FROM quotes").fetchone()[0]
        self.assertEqual(status, "pending_approval")

    def test_noop_writes_nothing(self):
        self.svc.change_status(self.qid, "pending_specialist", actor="S01")
        self.assertEqual(len(self.rows()), 1)

    def test_invalid_status_rolls_back_both_tables(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.svc.change_status(self.qid, "bogus", actor="S01")
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.svc.db.execute("SELECT status FROM quotes").fetchone()[0], "pending_specialist")

    def test_actor_required_and_unknown_quote(self):
        with self.assertRaises(ValueError):
            self.svc.change_status(self.qid, "approved", actor="")
        with self.assertRaises(KeyError):
            self.svc.change_status(999, "approved", actor="S01")
        self.assertEqual(len(self.rows()), 1)

    def test_audit_is_append_only(self):
        with self.assertRaises(sqlite3.DatabaseError):
            self.svc.db.execute("UPDATE audit SET actor = 'x'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.svc.db.execute("DELETE FROM audit")


if __name__ == "__main__":
    unittest.main()
