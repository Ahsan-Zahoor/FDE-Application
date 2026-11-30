"""HTTP API over QuoteService. Run: uvicorn app.api:app

Identity comes from the X-User-Id header (an approver_id from approvers.csv). There is no
password or token check, so run this behind something that authenticates callers.

Config (env): QUOTES_DB, REPORTING_DIR, RULES_PATH, STOCK_URL.
"""
from __future__ import annotations

import os
from typing import Callable, Optional

from fastapi import Depends, FastAPI, Header, HTTPException

from .data import DEFAULT_REPORTING_DIR, ROOT, ReportingData, connect
from .engine import load_rules
from .service import Forbidden, NotFound, QuoteService, StatusConflict, Unauthenticated
from .stock import StockClient


def default_service() -> QuoteService:
    return QuoteService(
        connect(os.environ.get("QUOTES_DB", "quotes.db"), check_same_thread=False),
        ReportingData(os.environ.get("REPORTING_DIR", str(DEFAULT_REPORTING_DIR))),
        StockClient(os.environ.get("STOCK_URL", "http://localhost:8080")),
        load_rules(os.environ.get("RULES_PATH", str(ROOT / "rules.yaml"))),
    )


def create_app(service: Optional[QuoteService] = None, factory: Callable[[], QuoteService] = default_service) -> FastAPI:
    """Build the API. With no service given, one is created on first request (no import-time I/O)."""
    app = FastAPI(title="Ridgeline quote approvals")
    holder = {"service": service}

    def get_service() -> QuoteService:
        if holder["service"] is None:
            holder["service"] = factory()
        return holder["service"]

    def current_user(x_user_id: Optional[str] = Header(None), svc: QuoteService = Depends(get_service)) -> str:
        try:
            return svc.get_user(x_user_id).approver_id
        except Unauthenticated as e:
            raise HTTPException(401, str(e))

    def act(fn, *args):
        try:
            return fn(*args)
        except NotFound as e:
            raise HTTPException(404, str(e))
        except Forbidden as e:
            raise HTTPException(403, str(e))
        except StatusConflict as e:
            raise HTTPException(409, str(e))

    @app.get("/quotes")
    def list_quotes(status: Optional[str] = None, _: str = Depends(current_user), svc: QuoteService = Depends(get_service)):
        return svc.list_quotes(status)

    @app.post("/quotes/{quote_id}/approve")
    def approve(quote_id: int, user: str = Depends(current_user), svc: QuoteService = Depends(get_service)):
        return act(svc.approve, quote_id, user)

    @app.post("/quotes/{quote_id}/reject")
    def reject(quote_id: int, user: str = Depends(current_user), svc: QuoteService = Depends(get_service)):
        return act(svc.reject, quote_id, user)

    @app.get("/audit")
    def audit(quote_id: Optional[int] = None, _: str = Depends(current_user), svc: QuoteService = Depends(get_service)):
        return svc.list_audit(quote_id)

    return app


app = create_app()
