-- The tables of the tool. Run every time the database is opened; existing tables are left alone.
--
-- Amounts and rates are TEXT on purpose: SQLite has no exact decimal type, and its REAL would
-- turn 125000.125 into a binary fraction. In a warehouse they would be NUMERIC.

CREATE TABLE IF NOT EXISTS loan_position (     -- every readable row of both files
    source         TEXT NOT NULL,              -- 'core' or 'ledger'
    line_no        INTEGER NOT NULL,           -- line in the file
    as_received    TEXT NOT NULL,              -- the whole row, untouched, as JSON
    loan_id        TEXT NOT NULL,
    currency       TEXT,
    principal      TEXT,
    interest_rate  TEXT,
    maturity_date  TEXT,
    status         TEXT,
    fingerprint    TEXT NOT NULL,
    PRIMARY KEY (source, line_no)              -- the same line cannot be stored twice
);

CREATE INDEX IF NOT EXISTS loan_position_by_loan ON loan_position (loan_id, source, line_no);

CREATE TABLE IF NOT EXISTS row_to_investigate (  -- unreadable rows, and rows that look odd
    source       TEXT NOT NULL,
    line_no      INTEGER NOT NULL,
    as_received  TEXT NOT NULL,
    loan_id      TEXT,                         -- empty if the row has none
    reason       TEXT NOT NULL,
    compared     TEXT NOT NULL,                -- 'no': could not be read; 'yes': only looks odd
    PRIMARY KEY (source, line_no)
);

CREATE TABLE IF NOT EXISTS load_progress (     -- how far each file is loaded
    source     TEXT PRIMARY KEY,
    last_line  INTEGER NOT NULL,
    finished   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS recon_run (
    run_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at     TEXT NOT NULL,
    rejected_rows  INTEGER NOT NULL            -- rows that could not be read
);

CREATE TABLE IF NOT EXISTS recon_result (
    run_id              INTEGER NOT NULL REFERENCES recon_run,
    loan_id             TEXT NOT NULL,
    status              TEXT NOT NULL,
    mismatched_fields   TEXT NOT NULL,
    core_fingerprint    TEXT,
    ledger_fingerprint  TEXT,
    PRIMARY KEY (run_id, loan_id)
);
