"""Read-only access to the reporting_db CSV export, plus service DB setup.

Nothing here opens a reporting_db file for writing.
"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORTING_DIR = ROOT / "reporting_db"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
DEFAULT_NOW = "2026-10-12T09:30:00-05:00"


def get_now() -> datetime:
    """The service's notion of NOW: env var NOW (ISO 8601 with offset), else the sample-run default."""
    return datetime.fromisoformat(os.environ.get("NOW") or DEFAULT_NOW)


@dataclass(frozen=True)
class Product:
    part_number: str
    description: str
    category: str
    unit: str
    list_price: Decimal
    status: str
    replaced_by: Optional[str]
    primary_warehouse: str


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    region: str
    pricing_tier: str


@dataclass(frozen=True)
class ContractPrice:
    customer_id: str
    part_number: str
    contract_price: Decimal
    valid_from: date
    valid_to: date

    def is_valid_on(self, day: date) -> bool:
        return self.valid_from <= day <= self.valid_to


@dataclass(frozen=True)
class Approver:
    approver_id: str
    name: str
    role: str
    region: str
    backup_approver_id: Optional[str]
    out_of_office_from: Optional[date]
    out_of_office_to: Optional[date]

    def is_out_on(self, day: date) -> bool:
        return bool(
            self.out_of_office_from
            and self.out_of_office_to
            and self.out_of_office_from <= day <= self.out_of_office_to
        )


class ReportingData:
    """In-memory, immutable snapshot of the nightly export."""

    def __init__(self, directory: Path = DEFAULT_REPORTING_DIR):
        self.directory = Path(directory)
        self.products: Dict[str, Product] = {}
        self.customers: Dict[str, Customer] = {}
        # (customer_id, part_number) -> contract prices (a pair may have several date ranges)
        self.contract_prices: Dict[Tuple[str, str], list] = {}
        self.approvers: Dict[str, Approver] = {}
        self.exported_at: datetime = self._load_metadata()
        self._load_products()
        self._load_customers()
        self._load_contract_prices()
        self._load_approvers()

    def _rows(self, name: str):
        with open(self.directory / name, newline="", encoding="utf-8") as f:
            yield from csv.DictReader(f)

    def _load_metadata(self) -> datetime:
        with open(self.directory / "export_metadata.json", encoding="utf-8") as f:
            return datetime.fromisoformat(json.load(f)["exported_at"])

    def _load_products(self) -> None:
        for r in self._rows("products.csv"):
            self.products[r["part_number"]] = Product(
                r["part_number"], r["description"], r["category"], r["unit"],
                Decimal(r["list_price"]), r["status"], r["replaced_by"] or None,
                r["primary_warehouse"],
            )

    def _load_customers(self) -> None:
        for r in self._rows("customers.csv"):
            self.customers[r["customer_id"]] = Customer(
                r["customer_id"], r["name"], r["region"], r["pricing_tier"]
            )

    def _load_contract_prices(self) -> None:
        for r in self._rows("contract_prices.csv"):
            cp = ContractPrice(
                r["customer_id"], r["part_number"], Decimal(r["contract_price"]),
                date.fromisoformat(r["valid_from"]), date.fromisoformat(r["valid_to"]),
            )
            self.contract_prices.setdefault((cp.customer_id, cp.part_number), []).append(cp)

    def _load_approvers(self) -> None:
        def d(v: str) -> Optional[date]:
            return date.fromisoformat(v) if v else None

        for r in self._rows("approvers.csv"):
            self.approvers[r["approver_id"]] = Approver(
                r["approver_id"], r["name"], r["role"], r["region"],
                r["backup_approver_id"] or None,
                d(r["out_of_office_from"]), d(r["out_of_office_to"]),
            )

    def contract_prices_for(self, customer_id: str, part_number: str) -> list:
        return self.contract_prices.get((customer_id, part_number), [])

    def price_for(self, customer_id: str, part_number: str, today: date):
        """Resolve the unit price before any discount.

        Returns (price, source, flags). source is "contract" or "list"; price is None when the
        part is not in products.csv. A contract price valid on `today` wins; otherwise the list
        price is used, and an expired (or not-yet-valid) contract price adds a flag.
        """
        product = self.products.get(part_number)
        contracts = self.contract_prices_for(customer_id, part_number)
        for cp in contracts:
            if cp.is_valid_on(today):
                return cp.contract_price, "contract", []
        flags = []
        if any(cp.valid_to < today for cp in contracts):
            flags.append("contract_price_expired")
        elif contracts:
            flags.append("contract_price_not_yet_valid")
        if product is None:
            return None, "list", flags + ["unknown_part"]
        return product.list_price, "list", flags


def connect(path: str = "quotes.db", check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the service database (not the reporting export) and ensure the schema exists.

    Pass check_same_thread=False when a lock-guarded service shares the connection across threads.
    """
    conn = sqlite3.connect(path, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    return conn
