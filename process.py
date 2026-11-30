#!/usr/bin/env python3
"""Process draft quotes through the approval service.

    python process.py                      # reads draft_quotes.json, writes quotes.db
                                           # and outputs/routing_results.json
    python process.py other.json --db x.db --out results.json

Needs the stock API (python mock_stock_api.py). If it is down, stock comes back "unavailable"
and every line is flagged for a specialist; nothing is guessed. Re-running is safe: drafts
already stored are skipped, and duplicate RFQs are recorded but get no approval request.
"""
import argparse
import json
import re
import sys
from pathlib import Path
from decimal import ROUND_HALF_UP, Decimal

from app.data import DEFAULT_REPORTING_DIR, ROOT, ReportingData, connect
from app.service import QuoteService
from app.stock import StockClient


CENT = Decimal("0.01")


def _money(v):
    """None stays None; anything else becomes a Decimal with exactly 2 places."""
    return None if v is None else Decimal(str(v)).quantize(CENT, ROUND_HALF_UP)


def render(result: dict) -> dict:
    """The CLI's output object. Fixed keys in a fixed order; null where a value doesn't apply
    (a duplicate has no tier, approver or totals); `flags` is always present."""
    eff = result["effective_discount"]
    return {
        "draft_id": result["draft_id"],
        "rfq_id": result["rfq_id"],
        "customer_id": result["customer_id"],
        "outcome": result["outcome"],
        "status": result["status"],
        "tier": result["tier"],
        "required_approver_id": result["required_approver_id"],
        "needs_specialist": result["needs_specialist"],
        "list_total": _money(result["list_total"]),
        "net_total": _money(result["net_total"]),
        "effective_discount_pct": None if eff is None else _money(Decimal(str(eff)) * 100),
        "duplicate_of": result["duplicate_of"],
        "flags": result["flags"],
    }


# Reason wording for each internal flag. Line-level flags only; see specialist_review_flags().
_REASONS = {
    "contract_price_expired": "contract price expired, list price used",
    "contract_price_not_yet_valid": "contract price not yet valid, list price used",
    "unknown_part": "part not in the product catalog, cannot be priced",
    "stock_not_found": "part not found in the stock API",
    "out_of_stock_everywhere": "out of stock in all warehouses",
    "stock_stale": "stock reading older than 24 hours",
    "stock_unavailable": "stock unavailable after retries",
}
_QUOTE_REASONS = {
    "reporting_export_stale": "reporting database export older than 36 hours",
    "no_approver_available": "no approver available (backup chain exhausted)",
}


def specialist_review_flags(result: dict, draft: dict) -> list:
    """[{line, reason}] for the deliverable. line is None for the whole quote. [] when none."""
    flags, lines = result["flags"], result["flags"]["lines"]
    confidence = {l["line"]: l.get("extraction_confidence") for l in draft["lines"]}
    out = []
    # If stock was unavailable for every line, say it once for the whole quote.
    all_down = bool(draft["lines"]) and all("stock_unavailable" in lines.get(str(l["line"]), []) for l in draft["lines"])
    for line_no in sorted(int(k) for k in lines):
        for flag in lines[str(line_no)]:
            if flag == "stock_unavailable" and all_down:
                continue
            if flag == "low_extraction_confidence":
                reason = "extraction confidence %.2f" % confidence[line_no]
            else:
                reason = _REASONS[flag]
            out.append({"line": line_no, "reason": reason})
    for flag in flags["quote"]:
        if flag in _QUOTE_REASONS:     # "duplicate" is reported through status/duplicate_of instead
            out.append({"line": None, "reason": _QUOTE_REASONS[flag]})
    if all_down:
        out.append({"line": None, "reason": _REASONS["stock_unavailable"]})
    return out


def routing_entry(result: dict, draft: dict) -> dict:
    """One object of outputs/routing_results.json.

    status: duplicate | specialist_only (no approver after the specialist) | approver_required.
    approver_id is who approves after the specialist (backup already applied); null when nobody does.
    """
    if result["status"] == "duplicate":
        status = "duplicate"
    elif result["tier"] == "specialist_only":
        status = "specialist_only"
    else:
        status = "approver_required"
    eff = result["effective_discount"]
    return {
        "draft_id": result["draft_id"],
        "status": status,
        "net_total": _money(result["net_total"]),
        "effective_discount_pct": None if eff is None else _money(Decimal(str(eff)) * 100),
        "approver_id": result["required_approver_id"] if status == "approver_required" else None,
        "specialist_review_flags": [] if status == "duplicate" else specialist_review_flags(result, draft),
        "duplicate_of": result["duplicate_of"],
    }


def write_results(entries: list, path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dumps(entries, indent=2) + "\n", encoding="utf-8")


def dumps(obj, indent=None) -> str:
    """json.dumps, but Decimals are written as plain numbers with their 2 decimal places (728.80)."""
    text = json.dumps(obj, indent=indent, default=lambda d: "\0%s\0" % d)
    return re.sub(r'"\\u0000([^"]*?)\\u0000"', r"\1", text)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("drafts", nargs="?", default=str(ROOT / "draft_quotes.json"), help="drafts JSON file")
    p.add_argument("--db", default="quotes.db")
    p.add_argument("--out", default=str(ROOT / "outputs" / "routing_results.json"), help="routing results file")
    p.add_argument("--rules", default=str(ROOT / "rules.yaml"))
    p.add_argument("--reporting-dir", default=str(DEFAULT_REPORTING_DIR))
    p.add_argument("--stock-url", default="http://localhost:8080")
    args = p.parse_args(argv)

    try:
        from app.engine import load_rules
        rules = load_rules(args.rules)
    except ImportError:
        sys.exit("PyYAML is required: pip install -r requirements.txt")

    service = QuoteService(connect(args.db), ReportingData(args.reporting_dir), StockClient(args.stock_url), rules)
    with open(args.drafts, encoding="utf-8") as f:
        drafts = json.load(f)["drafts"]
    entries = []
    for draft in drafts:
        result = service.submit_draft(draft)
        print(dumps(render(result)))
        entries.append(routing_entry(result, draft))
    write_results(entries, args.out)
    print("wrote %s" % args.out, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
