# Repo

Ridgeline quote approvals (FDE challenge data pack, all data fictional). The service takes draft quotes from the extraction team, prices them from the reporting database, checks stock, flags what needs a specialist, and routes each quote to the right approver. It never writes to SAP or to the reporting database.

| Path | What it is |
|---|---|
| `draft_quotes.json` | 10 draft quotes produced by the extraction team |
| `approval_rules.md` | Ridgeline's approval policy (source of truth) |
| `rules.yaml` | That policy as configuration: thresholds, tiers, the fixed clock |
| `reporting_db/` | Read-only nightly CSV export from SAP, plus `export_metadata.json` |
| `stock_api.md`, `mock_stock_api.py`, `stock_fixture.json` | Stock API spec and a local mock |
| `app/data.py` | Read-only loader for `reporting_db/`; opens the service's SQLite database |
| `app/schema.sql` | `quotes` and append-only `audit` tables |
| `app/stock.py` | Stock API client (retries, flags) |
| `app/engine.py` | Pricing, flags and approver selection; no I/O |
| `app/service.py` | Duplicate check, orchestration, state changes, audit |
| `app/api.py` | HTTP API (`app.api:app`) |
| `process.py` | CLI that processes `draft_quotes.json` and writes `outputs/routing_results.json` |
| `outputs/routing_results.json` | Deliverable: one routing object per draft, in draft order |
| `tests/` | `unittest` tests |

# How to run

Python 3.9+. Install dependencies once:

```
pip install -r requirements.txt
```

Start the stock API mock (leave it running in its own terminal; 10% of requests fail with 503 by default, add `MOCK_FAILURE_RATE=0` to turn that off):

```
python mock_stock_api.py
```

Process the drafts. This reads `draft_quotes.json`, writes `quotes.db` in the current folder, writes the deliverable `outputs/routing_results.json` (all 10 drafts, in file order) and prints one JSON object per draft. It is safe to re-run: stored drafts come back as `already_processed`. Delete `quotes.db` to start over.

```
python3 process.py
```

Start the API on http://localhost:8000. Run `process.py` first so there is data. It reads `quotes.db` from the folder you start it in (override with `QUOTES_DB`):

```
python3 -m uvicorn app.api:app --port 8000
```

Every request needs an `X-User-Id` header holding an `approver_id` from `reporting_db/approvers.csv`:

```
curl -H "X-User-Id: S01" localhost:8000/quotes
curl -H "X-User-Id: S01" localhost:8000/audit
curl -X POST -H "X-User-Id: S01" localhost:8000/quotes/1/approve
curl -X POST -H "X-User-Id: U01" localhost:8000/quotes/1/reject
```

Run the tests:

```
python3 -m unittest discover -s tests -t .
```

The service's clock is fixed at `2026-10-12T09:30:00-05:00` to match the sample drafts. Set the `NOW` environment variable (ISO 8601 with offset) to change it.

# Approach

- **Policy is configuration.** `rules.yaml` holds every threshold from `approval_rules.md`. The engine reads it; nothing is hard-coded.
- **Pricing.** A contract price valid today wins, otherwise the list price; an expired contract price is flagged. The draft's discount is applied on top, per line, rounded to the cent (`Decimal`, not floats). Effective discount is `1 - net total / list total` over the whole quote.
- **Routing.** Tiers are first match wins: over 25% goes to the VP, over 15% or net of $25,000 or more goes to the regional manager for the customer's region, otherwise the specialist who prepared the draft. An approver who is out of office today is replaced by their `backup_approver_id`.
- **Specialist flags.** Low extraction confidence (under 0.85), expired contract price, unknown part, part not found, out of stock everywhere, stock reading older than 24h, stock unavailable, and a reporting export older than 36h.
- **Approval flow.** `pending_specialist` (any quote specialist signs first) then `pending_approval` (only the routed approver can approve) then `approved`. Reject is allowed at either stage by whoever may approve there.
- **Duplicates.** Same `rfq_id` and same lines within 24h is stored as `duplicate` with `duplicate_of` set. It gets no approval request and no stock calls.
- **Audit.** Every state change writes an `audit` row (who, when, status before and after) in the same transaction as the change. The table rejects `UPDATE` and `DELETE`.

# Reliability

- **Stock API.** 4 attempts, 2 s timeout, exponential backoff (0.5 s, 1 s, 2 s, or the server's `retry_after_seconds` if longer). Requests go out in batches of 50, and a failed batch does not affect the others.
- **Flagged, not blocked.** If the stock API stays down, the quote is still priced and routed. Every affected line is flagged `stock_unavailable` and a specialist has to confirm. A stock quantity is never guessed or reused.
- **Read-only data.** `reporting_db/` is only ever opened for reading, and nothing in the service talks to SAP.
- **Stale data is visible.** Old stock readings and an old reporting export become flags rather than silent assumptions.
- **Idempotent.** Re-processing a `draft_id` that is already stored changes nothing.
- **Atomic.** A quote row, its status changes and their audit rows commit or roll back together. Status changes check the current status, so two people acting at once cannot both succeed.
- **Tests.** Cover each tier, the exact 15% and 25% boundaries, net total of exactly $25,000, a manager out of office, duplicates, stock API down, and API roles.

# Production

This is the proposed deployment. The repo today runs the same logic with SQLite, a CSV-backed reporting snapshot and a header-based user id.

```mermaid
flowchart LR
    users([Specialists and approvers]) --> sso[SSO / identity provider]
    sso --> api[Quote approvals API]

    extraction([Extraction team]) --> queue[[Draft queue]]
    queue --> worker[Draft processor]

    api --> pg[(Postgres: quotes + audit)]
    worker --> pg

    sap[(SAP)] -. nightly export .-> reportingdb[(Reporting DB)]
    reportingdb -- read-only connection --> api
    reportingdb -- read-only connection --> worker

    worker --> stock[Stock API]
    api --> notify[Notification service]
    worker --> notify
    api --> metrics[Metrics]
    worker --> metrics
```

There is no arrow into SAP or into the reporting DB: neither has a write path from this service.

- **Identity.** The API sits behind SSO. The SSO identity replaces the `X-User-Id` header, and the approver table maps it to a role.
- **Postgres** replaces SQLite for `quotes` and `audit`. The audit table keeps its append-only rule (revoke `UPDATE` and `DELETE`, or keep the triggers).
- **Draft queue.** The extraction team publishes drafts to a queue and the processor consumes them. Delivery is at least once, which is safe because `draft_id` makes reprocessing a no-op and duplicate RFQs are detected.
- **Reporting DB.** Connected with a read-only database user. The export-age check (36h) stays in place.
- **Stock API.** Same client and retry rules as today. If it is down, drafts are still processed and flagged.
- **Notifications.** Sent when a quote is routed to someone, when a specialist signs off and the quote moves to the approver, and when a decision is made.
- **Metrics.** Quotes by outcome and tier, stock API failures and retries, time spent in each status, flags raised, duplicates, and queue depth.
