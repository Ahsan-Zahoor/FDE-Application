"""Pure rules engine: prices a draft, flags lines, picks the approver. No I/O.

Takes the ReportingData snapshot, stock readings and the rules config (rules.yaml)
and returns a decision. All thresholds come from the config.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, List, Optional

CENT = Decimal("0.01")


@dataclass
class PricedLine:
    line: int
    part_number: str
    quantity: int
    list_price: Optional[Decimal] = None
    unit_price: Optional[Decimal] = None      # contract or list, before discount
    net_unit_price: Optional[Decimal] = None  # after proposed_discount_pct
    list_total: Decimal = Decimal("0.00")     # list_price * quantity
    net_total: Decimal = Decimal("0.00")      # unit_price * quantity * (1 - discount), rounded to cents
    price_source: str = "list"                # "contract" | "list"
    flags: List[str] = field(default_factory=list)


@dataclass
class PricedQuote:
    lines: List[PricedLine]
    discount_pct: Decimal
    list_total: Decimal
    net_total: Decimal
    effective_discount: Decimal   # 1 - net_total / list_total, as a 0..1 fraction
    flags: List[str] = field(default_factory=list)


@dataclass
class Decision:
    quote: PricedQuote
    tier: str                                # name of the matching approval tier
    required_approver_id: Optional[str]      # None if nobody in the backup chain is available
    original_approver_id: Optional[str]      # who the tier selected before any out-of-office reroute
    needs_specialist: bool                   # any line flagged: specialist reviews before routing
    flags: List[str] = field(default_factory=list)


def load_rules(path: str = "rules.yaml") -> Dict[str, Any]:
    import yaml  # PyYAML, imported lazily so the rest of the package has no hard dependency

    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def price_quote(draft: dict, reporting, now: datetime) -> PricedQuote:
    """Price every line (rules 3-6).

    Unit price is the customer's contract price if valid on NOW's date, else the list price.
    An expired contract price is flagged on the line. The draft's proposed_discount_pct is applied
    on top. Effective discount compares the net total against the quote total at list price.
    Lines whose part is unknown have no price: they are flagged and left out of the totals.
    """
    today = now.date()
    discount_pct = Decimal(str(draft.get("proposed_discount_pct", 0)))
    factor = (Decimal(100) - discount_pct) / Decimal(100)
    lines: List[PricedLine] = []
    for raw in draft["lines"]:
        qty = raw["quantity"]
        price, source, flags = reporting.price_for(draft["customer_id"], raw["part_number"], today)
        line = PricedLine(raw["line"], raw["part_number"], qty, price_source=source, flags=list(flags))
        product = reporting.products.get(raw["part_number"])
        if price is not None and product is not None:
            line.list_price = product.list_price
            line.unit_price = price
            line.net_unit_price = (price * factor).quantize(CENT, ROUND_HALF_UP)
            line.list_total = (product.list_price * qty).quantize(CENT, ROUND_HALF_UP)
            line.net_total = (price * qty * factor).quantize(CENT, ROUND_HALF_UP)
        lines.append(line)
    list_total = sum((l.list_total for l in lines), Decimal("0.00"))
    net_total = sum((l.net_total for l in lines), Decimal("0.00"))
    effective = (Decimal(1) - net_total / list_total) if list_total else Decimal(0)
    return PricedQuote(lines, discount_pct, list_total, net_total, effective)


def _num(v) -> Decimal:
    return Decimal(str(v))


def _matches(when: Dict[str, Any], discount: Decimal, net_total: Decimal) -> bool:
    """Evaluate a tier condition from rules.yaml. Empty condition matches everything."""
    ok = True
    for key, val in when.items():
        if key == "any":
            ok = ok and any(_matches(c, discount, net_total) for c in val)
        elif key == "all":
            ok = ok and all(_matches(c, discount, net_total) for c in val)
        elif key == "discount_gt":
            ok = ok and discount > _num(val)
        elif key == "discount_gte":
            ok = ok and discount >= _num(val)
        elif key == "net_total_gt":
            ok = ok and net_total > _num(val)
        elif key == "net_total_gte":
            ok = ok and net_total >= _num(val)
        else:
            raise ValueError(f"unknown condition {key!r} in approval_tiers")
    return ok


def select_tier(rules: Dict[str, Any], discount: Decimal, net_total: Decimal) -> Dict[str, Any]:
    """First matching tier wins."""
    for tier in rules["approval_tiers"]:
        if _matches(tier.get("when") or {}, discount, net_total):
            return tier
    raise ValueError("no approval tier matched; add a catch-all `when: {}` tier")


def _pick_approver(tier: Dict[str, Any], draft: dict, reporting):
    spec = tier["approver"]
    candidates = [a for a in reporting.approvers.values() if a.role == spec["role"]]
    match = spec.get("match")
    if match == "customer_region":
        region = reporting.customers[draft["customer_id"]].region
        candidates = [a for a in candidates if a.region == region]
    elif match == "prepared_by":
        preparer = [a for a in candidates if a.approver_id == draft.get("prepared_by")]
        candidates = preparer or candidates
    return candidates[0] if candidates else None


def resolve_out_of_office(approver, reporting, today, follow_backup: bool = True):
    """Return `approver`, or their backup (and the backup's backup...) while out of office today.

    Returns None if the chain runs out or loops.
    """
    seen = set()
    while approver is not None and approver.is_out_on(today):
        if not follow_backup or approver.approver_id in seen:
            return None
        seen.add(approver.approver_id)
        approver = reporting.approvers.get(approver.backup_approver_id)
    return approver


def flag_low_confidence(priced: PricedQuote, draft: dict, rules: Dict[str, Any]) -> None:
    """Rule 8: flag lines whose extraction_confidence is below the configured minimum."""
    minimum = _num(rules["specialist_review"]["min_extraction_confidence"])
    confidence = {l["line"]: l.get("extraction_confidence") for l in draft["lines"]}
    for line in priced.lines:
        c = confidence.get(line.line)
        if c is not None and _num(c) < minimum:
            line.flags.append("low_extraction_confidence")


_STOCK_FLAG_TOGGLES = {
    "out_of_stock_everywhere": "flag_out_of_stock_everywhere",
    "stock_not_found": "flag_stock_not_found",
}


def flag_stock(priced: PricedQuote, stock: dict, rules: Dict[str, Any]) -> None:
    """Rules 9-10: add the flags from stock.StockClient.lookup (StockCheck per part) to each line.

    Parts missing from `stock` are left alone; the caller decides whether it looked them up.
    """
    review = rules["specialist_review"]
    for line in priced.lines:
        check = stock.get(line.part_number)
        if check is None:
            continue
        for flag in check.flags:
            toggle = _STOCK_FLAG_TOGGLES.get(flag)
            if toggle is None or review.get(toggle, True):
                line.flags.append(flag)


def flag_stale_export(priced: PricedQuote, reporting, rules: Dict[str, Any], now: datetime) -> None:
    """Rule 10: the reporting DB export must be younger than max_export_age_hours."""
    limit = timedelta(hours=rules["specialist_review"]["max_export_age_hours"])
    if now - reporting.exported_at > limit:
        priced.flags.append("reporting_export_stale")


def evaluate(draft: dict, reporting, stock: dict, rules: Dict[str, Any], now: datetime) -> Decision:
    """Price the draft, apply every specialist-review flag, and pick the approver.

    `stock` maps part_number -> stock.StockCheck for the parts that were looked up.
    """
    priced = price_quote(draft, reporting, now)
    flag_low_confidence(priced, draft, rules)
    flag_stock(priced, stock, rules)
    flag_stale_export(priced, reporting, rules, now)
    tier = select_tier(rules, priced.effective_discount, priced.net_total)
    original = _pick_approver(tier, draft, reporting)
    final = resolve_out_of_office(
        original, reporting, now.date(), rules.get("route_to_backup_when_out_of_office", True)
    )
    flags = list(priced.flags)
    if final is None:
        flags.append("no_approver_available")
    return Decision(
        quote=priced,
        tier=tier["name"],
        required_approver_id=final.approver_id if final else None,
        original_approver_id=original.approver_id if original else None,
        needs_specialist=bool(priced.flags) or any(l.flags for l in priced.lines),
        flags=flags,
    )
