import unittest
from datetime import datetime

from fastapi.testclient import TestClient

from app.api import create_app
from app.data import ReportingData, connect
from app.service import QuoteService

NOW = datetime.fromisoformat("2026-10-12T09:30:00-05:00")
DRAFT = {"draft_id": "DQ-1", "rfq_id": "RFQ-1", "customer_id": "C1001", "lines": [{"line": 1, "part_number": "RL143309", "quantity": 4}]}


def h(user):
    return {"X-User-Id": user} if user else {}


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.svc = QuoteService(connect(":memory:", check_same_thread=False), ReportingData(), None, {}, clock=lambda: NOW)
        self.qid = self.svc.create_quote(DRAFT)
        # route to Priya Nair (West regional manager); in the real flow the engine sets this
        self.svc.db.execute("UPDATE quotes SET required_approver_id = 'U01' WHERE id = ?", (self.qid,))
        self.c = TestClient(create_app(self.svc))

    def post(self, action, user):
        return self.c.post(f"/quotes/{self.qid}/{action}", headers=h(user))

    def status(self):
        return self.c.get("/quotes", headers=h("U01")).json()[0]["status"]

    def test_auth(self):
        self.assertEqual(self.c.get("/quotes").status_code, 401)
        self.assertEqual(self.c.get("/quotes", headers=h("nobody")).status_code, 401)
        self.assertEqual(self.c.get("/audit").status_code, 401)
        self.assertEqual(self.post("approve", None).status_code, 401)

    def test_full_flow(self):
        self.assertEqual(self.status(), "pending_specialist")
        r = self.post("approve", "S01")
        self.assertEqual((r.status_code, r.json()["status"]), (200, "pending_approval"))
        r = self.post("approve", "U01")
        self.assertEqual((r.status_code, r.json()["status"]), (200, "approved"))
        trail = self.c.get("/audit", headers=h("S01")).json()
        self.assertEqual([(a["actor"], a["before"], a["after"]) for a in trail],
                         [("system", None, "pending_specialist"),
                          ("S01", "pending_specialist", "pending_approval"),
                          ("U01", "pending_approval", "approved")])

    def test_routed_approver_cannot_go_first_and_only_specialists_sign_first(self):
        self.assertEqual(self.post("approve", "U01").status_code, 403)   # manager before specialist
        self.assertEqual(self.post("approve", "U05").status_code, 403)   # VP is not a specialist
        self.assertEqual(self.status(), "pending_specialist")

    def test_only_the_routed_approver_can_approve(self):
        self.post("approve", "S01")
        for other in ("S02", "U02", "U05", "S01"):
            self.assertEqual(self.post("approve", other).status_code, 403, other)
        self.assertEqual(self.status(), "pending_approval")

    def test_reject_follows_same_permissions(self):
        self.assertEqual(self.post("reject", "U01").status_code, 403)
        self.post("approve", "S01")
        self.assertEqual(self.post("reject", "S01").status_code, 403)
        r = self.post("reject", "U01")
        self.assertEqual((r.status_code, r.json()["status"]), (200, "rejected"))

    def test_finished_quotes_conflict_and_missing_quote(self):
        self.post("reject", "S02")
        self.assertEqual(self.post("approve", "S01").status_code, 409)
        self.assertEqual(self.c.post("/quotes/99/approve", headers=h("S01")).status_code, 404)

    def test_filters(self):
        self.assertEqual(len(self.c.get("/quotes?status=approved", headers=h("S01")).json()), 0)
        self.assertEqual(len(self.c.get(f"/audit?quote_id={self.qid}", headers=h("S01")).json()), 1)


if __name__ == "__main__":
    unittest.main()
