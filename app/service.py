"""Orchestration: dedupe, fetch stock, run the engine, persist quote + audit rows."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Dict, Optional

from .data import Approver, ReportingData, get_now
from .engine import evaluate
from .stock import StockClient


def _json_default(o):
    if isinstance(o, Decimal):
        return str(o)
    if is_dataclass(o):
        return asdict(o)
    raise TypeError(type(o))


PENDING_SPECIALIST = "pending_specialist"
PENDING_APPROVAL = "pending_approval"
APPROVED = "approved"
REJECTED = "rejected"
SPECIALIST_ROLE = "quote_specialist"


class Unauthenticated(Exception):
    """No user, or a user id not in approvers.csv."""


class Forbidden(Exception):
    """The user may not act on this quote at its current stage."""


class NotFound(Exception):
    pass


class StatusConflict(Exception):
    """The quote is not in a state that allows this action (or changed underneath us)."""


class QuoteService:
    def __init__(
        self,
        db: sqlite3.Connection,
        reporting: ReportingData,
        stock: StockClient,
        rules: Dict[str, Any],
        clock: Callable[[], datetime] = get_now,
    ):
        self.db = db
        self.reporting = reporting
        self.stock = stock
        self.rules = rules
        self.lock = threading.RLock()   # the API shares one sqlite connection across threads
        self.clock = clock   # same NOW as pricing, so audit times agree with the rest of the run

    def find_duplicate(self, draft: dict, now: datetime) -> Optional[sqlite3.Row]:
        """Rule 11: an earlier non-duplicate quote with the same rfq_id and lines, received within the window."""
        cutoff = now - timedelta(hours=self.rules["duplicates"]["window_hours"])
        for row in self.db.execute(
            "SELECT * FROM quotes WHERE rfq_id = ? AND lines_fingerprint = ? AND status != 'duplicate' ORDER BY id",
            (draft["rfq_id"], self._fingerprint(draft)),
        ):
            if datetime.fromisoformat(row["received_at"]) >= cutoff:
                return row
        return None

    def submit_draft(self, draft: dict, actor: str = "system") -> dict:
        """Process one draft: duplicate check, stock, price, route, store, audit.

        Every new quote starts at pending_specialist, because a specialist signs off on all of them.
        A duplicate gets no approval request: it is stored as status 'duplicate' pointing at the original.
        Re-submitting a draft_id that is already stored is a no-op that returns the stored quote.
        """
        with self.lock:
            now = self.clock()
            existing = self.db.execute("SELECT * FROM quotes WHERE draft_id = ?", (draft["draft_id"],)).fetchone()
            if existing:
                return {**self._quote_dict(existing), "outcome": "already_processed"}
            original = self.find_duplicate(draft, now)
            if original:
                with self.db:
                    qid = self._insert_quote(draft, "duplicate", actor, now, {
                        "duplicate_of": original["id"],
                        "specialist_flags": json.dumps({"quote": ["duplicate"], "lines": {}}),
                    })
                    self.record_audit(qid, actor, "duplicate_detected", "duplicate_of", None, original["id"], at=now)
                return {**self._quote_dict(self.db.execute("SELECT * FROM quotes WHERE id = ?", (qid,)).fetchone()),
                        "outcome": "duplicate"}

            # Network I/O happens before the transaction opens.
            parts = [l["part_number"] for l in draft["lines"]]
            stock = self.stock.lookup(parts, now, self.rules["specialist_review"]["max_stock_age_hours"])
            d = evaluate(draft, self.reporting, stock, self.rules, now)
            q = d.quote
            line_flags = {str(l.line): l.flags for l in q.lines if l.flags}
            with self.db:
                qid = self._insert_quote(draft, PENDING_SPECIALIST, actor, now, {
                    "list_total": float(q.list_total), "net_total": float(q.net_total),
                    "effective_discount": float(q.effective_discount),
                    "required_approver_id": d.required_approver_id,
                    "specialist_flags": json.dumps({"quote": d.flags, "lines": line_flags}),
                    "priced_json": json.dumps(q.lines, default=_json_default),
                })
                self.record_audit(qid, actor, "routed_" + d.tier, "required_approver_id",
                                  d.original_approver_id, d.required_approver_id, at=now)
                if d.flags or line_flags:
                    self.record_audit(qid, actor, "flagged_for_specialist", "specialist_flags", None,
                                      {"quote": d.flags, "lines": line_flags}, at=now)
            return {**self._quote_dict(self.db.execute("SELECT * FROM quotes WHERE id = ?", (qid,)).fetchone()),
                    "outcome": "created"}

    # --- audit -------------------------------------------------------------------------------

    def record_audit(
        self,
        quote_id: int,
        actor: str,
        action: str,
        field: Optional[str] = None,
        before: Any = None,
        after: Any = None,
        at: Optional[datetime] = None,
    ) -> None:
        """Append one audit row (rule 12). before/after are stored JSON-encoded.

        Runs inside the caller's transaction, so the audit row commits or rolls back together
        with the change it describes. The table itself rejects UPDATE and DELETE.
        """
        if not actor:
            raise ValueError("audit entries need an actor")
        self.db.execute(
            "INSERT INTO audit (quote_id, at, actor, action, field, before, after) VALUES (?,?,?,?,?,?,?)",
            (
                quote_id,
                (at or self.clock()).isoformat(),
                actor,
                action,
                field,
                None if before is None else json.dumps(before),
                None if after is None else json.dumps(after),
            ),
        )

    # --- state changes -----------------------------------------------------------------------

    @staticmethod
    def _fingerprint(draft: dict) -> str:
        lines = sorted((l["part_number"], l["quantity"]) for l in draft["lines"])
        return hashlib.sha256(json.dumps(lines).encode()).hexdigest()

    def _insert_quote(self, draft: dict, status: str, actor: str, now: datetime, extra: Optional[dict] = None) -> int:
        """Insert a quote and audit its creation. Caller owns the transaction."""
        cols = {
            "draft_id": draft["draft_id"], "rfq_id": draft["rfq_id"], "customer_id": draft["customer_id"],
            "lines_fingerprint": self._fingerprint(draft), "received_at": now.isoformat(),
            "status": status, "draft_json": json.dumps(draft), **(extra or {}),
        }
        cur = self.db.execute(
            f"INSERT INTO quotes ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", list(cols.values())
        )
        self.record_audit(cur.lastrowid, actor, "quote_created", "status", None, status, at=now)
        return cur.lastrowid

    def create_quote(self, draft: dict, actor: str = "system", status: str = PENDING_SPECIALIST) -> int:
        """Insert a quote row and audit its creation (no status -> `status`)."""
        now = self.clock()
        with self.db:
            return self._insert_quote(draft, status, actor, now)

    def change_status(self, quote_id: int, new_status: str, actor: str) -> None:
        """Move a quote to `new_status` and audit who/when/before/after, atomically.

        All status changes must go through here. A no-op (same status) writes nothing.
        An invalid status raises sqlite3.IntegrityError and leaves both tables untouched.
        """
        with self.db:
            row = self.db.execute("SELECT status FROM quotes WHERE id = ?", (quote_id,)).fetchone()
            if row is None:
                raise KeyError(f"no quote {quote_id}")
            old = row["status"]
            if old == new_status:
                return
            cur = self.db.execute(
                "UPDATE quotes SET status = ? WHERE id = ? AND status = ?", (new_status, quote_id, old)
            )
            if cur.rowcount != 1:   # someone else moved it first
                raise StatusConflict(f"quote {quote_id} changed status concurrently")
            self.record_audit(quote_id, actor, "status_change", "status", old, new_status)

    # --- approval flow -----------------------------------------------------------------------
    # pending_specialist --(any quote specialist)--> pending_approval --(routed approver only)--> approved
    # reject is allowed at either pending stage by whoever may approve at that stage.

    def get_user(self, user_id: Optional[str]) -> Approver:
        user = self.reporting.approvers.get(user_id or "")
        if user is None:
            raise Unauthenticated("missing or unknown X-User-Id")
        return user

    def _quote_for_action(self, quote_id: int, user: Approver) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        if row is None:
            raise NotFound(f"no quote {quote_id}")
        if row["status"] == PENDING_SPECIALIST:
            if user.role != SPECIALIST_ROLE:
                raise Forbidden("a quote specialist must sign off first")
        elif row["status"] == PENDING_APPROVAL:
            if user.approver_id != row["required_approver_id"]:
                raise Forbidden("only the routed approver can act on this quote")
        else:
            raise StatusConflict(f"quote is {row['status']}, not awaiting a decision")
        return row

    def approve(self, quote_id: int, user_id: Optional[str]) -> dict:
        with self.lock:
            user = self.get_user(user_id)
            row = self._quote_for_action(quote_id, user)
            new = PENDING_APPROVAL if row["status"] == PENDING_SPECIALIST else APPROVED
            self.change_status(quote_id, new, user.approver_id)
            return self._quote_dict(self.db.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone())

    def reject(self, quote_id: int, user_id: Optional[str]) -> dict:
        with self.lock:
            user = self.get_user(user_id)
            self._quote_for_action(quote_id, user)
            self.change_status(quote_id, REJECTED, user.approver_id)
            return self._quote_dict(self.db.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone())

    # --- reads -------------------------------------------------------------------------------

    def _quote_dict(self, r: sqlite3.Row) -> dict:
        flags = json.loads(r["specialist_flags"])
        tier = None
        if r["status"] != "duplicate":   # tier is recorded in the audit trail as routed_<tier>
            routed = self.db.execute(
                "SELECT action FROM audit WHERE quote_id = ? AND action LIKE 'routed\\_%' ESCAPE '\\' ORDER BY id LIMIT 1",
                (r["id"],),
            ).fetchone()
            tier = routed["action"][len("routed_"):] if routed else None
        original = None
        if r["duplicate_of"] is not None:
            original = self.db.execute("SELECT draft_id FROM quotes WHERE id = ?", (r["duplicate_of"],)).fetchone()[0]
        return {
            "id": r["id"], "draft_id": r["draft_id"], "rfq_id": r["rfq_id"], "customer_id": r["customer_id"],
            "status": r["status"], "received_at": r["received_at"], "tier": tier,
            "required_approver_id": r["required_approver_id"],
            "list_total": r["list_total"], "net_total": r["net_total"],
            "effective_discount": r["effective_discount"],
            "needs_specialist": None if r["status"] == "duplicate" else bool(flags.get("quote") or flags.get("lines")),
            "duplicate_of": original, "flags": flags,
        }

    def list_quotes(self, status: Optional[str] = None) -> list:
        with self.lock:
            sql, args = "SELECT * FROM quotes", ()
            if status:
                sql, args = sql + " WHERE status = ?", (status,)
            return [self._quote_dict(r) for r in self.db.execute(sql + " ORDER BY id", args)]

    def list_audit(self, quote_id: Optional[int] = None) -> list:
        with self.lock:
            sql, args = "SELECT * FROM audit", ()
            if quote_id is not None:
                sql, args = sql + " WHERE quote_id = ?", (quote_id,)
            out = []
            for r in self.db.execute(sql + " ORDER BY id", args):
                d = dict(r)
                d["before"] = None if d["before"] is None else json.loads(d["before"])
                d["after"] = None if d["after"] is None else json.loads(d["after"])
                out.append(d)
            return out
