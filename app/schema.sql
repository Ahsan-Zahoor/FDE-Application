-- Service-owned SQLite database. The reporting_db CSVs are never written to.

CREATE TABLE IF NOT EXISTS quotes (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id              TEXT NOT NULL UNIQUE,
    rfq_id                TEXT NOT NULL,
    customer_id           TEXT NOT NULL,
    lines_fingerprint     TEXT NOT NULL,          -- hash of normalized lines, for duplicate detection
    received_at           TEXT NOT NULL,          -- ISO 8601 with offset
    status                TEXT NOT NULL DEFAULT 'pending_specialist'
        CHECK (status IN ('pending_specialist', 'pending_approval', 'approved',
                          'rejected', 'sent', 'duplicate')),
    duplicate_of          INTEGER REFERENCES quotes(id),
    list_total            REAL,
    net_total             REAL,
    effective_discount    REAL,                   -- 0..1
    required_approver_id  TEXT,
    specialist_flags      TEXT NOT NULL DEFAULT '{}',  -- JSON {"quote": [flags], "lines": {line_no: [flags]}}
    draft_json            TEXT NOT NULL,          -- original draft as received
    priced_json           TEXT                    -- priced lines after the engine ran
);

CREATE INDEX IF NOT EXISTS idx_quotes_rfq ON quotes (rfq_id, received_at);

-- Append-only record of every action (rule 12).
CREATE TABLE IF NOT EXISTS audit (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    quote_id  INTEGER NOT NULL REFERENCES quotes(id),
    at        TEXT NOT NULL,                      -- ISO 8601 with offset
    actor     TEXT NOT NULL,                      -- approver_id, specialist id, or 'system'
    action    TEXT NOT NULL,
    field     TEXT,                               -- edited field, if any
    before    TEXT,                               -- JSON-encoded previous value
    after     TEXT                                -- JSON-encoded new value
);

CREATE INDEX IF NOT EXISTS idx_audit_quote ON audit (quote_id, at);

CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;

CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
