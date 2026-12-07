"""SQLite connection factory, schema DDL, append-only triggers and the write-transaction helper."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

DEFAULT_DB_PATH = "ledger.db"
BUSY_TIMEOUT_MS = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS firms (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_keys (
    id          INTEGER PRIMARY KEY,
    firm_id     INTEGER NOT NULL REFERENCES firms(id),
    key_hash    TEXT NOT NULL UNIQUE,               -- sha256 hex of the raw key; raw key never stored
    role        TEXT NOT NULL CHECK (role IN ('writer', 'reader', 'support')),
    name        TEXT NOT NULL,                      -- recorded as the audit actor
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS clients (
    id          INTEGER PRIMARY KEY,
    firm_id     INTEGER NOT NULL REFERENCES firms(id),
    client_ref  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (firm_id, client_ref),
    UNIQUE (id, firm_id)                            -- target of the composite FK below
);

CREATE TABLE IF NOT EXISTS transactions (
    id                  INTEGER PRIMARY KEY,
    firm_id             INTEGER NOT NULL REFERENCES firms(id),
    client_id           INTEGER NOT NULL,
    type                TEXT NOT NULL CHECK (type IN (
                            'deposit', 'withdrawal', 'fee',
                            'transfer_in', 'transfer_out', 'reversal')),
    amount_minor        INTEGER NOT NULL,           -- signed: balance = SUM(amount_minor)
    currency            TEXT NOT NULL,
    occurred_at         TEXT NOT NULL,              -- business date, YYYY-MM-DD
    recorded_at         TEXT NOT NULL,              -- UTC ISO timestamp of insertion
    external_id         TEXT,
    reverses_id         INTEGER UNIQUE REFERENCES transactions(id),  -- reversed at most once
    transfer_id         TEXT,
    reason              TEXT,
    possible_duplicate  INTEGER NOT NULL DEFAULT 0 CHECK (possible_duplicate IN (0, 1)),
    created_by          TEXT NOT NULL,
    -- A transaction's client must belong to the same firm as the transaction.
    FOREIGN KEY (client_id, firm_id) REFERENCES clients(id, firm_id),
    -- Last line of defence for money correctness: the sign must match the type.
    CHECK (
        (type IN ('deposit', 'transfer_in') AND amount_minor > 0)
        OR (type IN ('withdrawal', 'fee', 'transfer_out') AND amount_minor < 0)
        OR (type = 'reversal' AND amount_minor <> 0)
    ),
    CHECK ((type = 'reversal') = (reverses_id IS NOT NULL)),
    CHECK (type <> 'reversal' OR reason IS NOT NULL)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_transactions_firm_external_id
    ON transactions (firm_id, external_id) WHERE external_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_transactions_balance
    ON transactions (firm_id, client_id, currency, occurred_at);

CREATE TABLE IF NOT EXISTS import_batches (
    id               INTEGER PRIMARY KEY,
    firm_id          INTEGER NOT NULL REFERENCES firms(id),
    idempotency_key  TEXT NOT NULL,
    request_hash     TEXT NOT NULL,
    result_json      TEXT,                          -- NULL until the import has finished
    created_by       TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    UNIQUE (firm_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id            INTEGER PRIMARY KEY,
    firm_id       INTEGER NOT NULL REFERENCES firms(id),
    actor         TEXT NOT NULL,
    action        TEXT NOT NULL,
    entity        TEXT NOT NULL,
    entity_id     TEXT NOT NULL,
    details_json  TEXT NOT NULL,
    at            TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_audit_log_firm_at ON audit_log (firm_id, at);

-- History can never be rewritten: block UPDATE and DELETE on the ledger and the audit trail.
CREATE TRIGGER IF NOT EXISTS transactions_no_update BEFORE UPDATE ON transactions
BEGIN SELECT RAISE(ABORT, 'transactions are append-only'); END;

CREATE TRIGGER IF NOT EXISTS transactions_no_delete BEFORE DELETE ON transactions
BEGIN SELECT RAISE(ABORT, 'transactions are append-only'); END;

CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;
"""


def get_db_path() -> str:
    return os.environ.get("LEDGER_DB", DEFAULT_DB_PATH)


def to_utc_iso(moment: datetime) -> str:
    """Fixed-width UTC timestamp (always 6 microsecond digits, always +00:00), so stored
    timestamps compare correctly as plain strings in SQL."""
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def utc_now_iso() -> str:
    return to_utc_iso(datetime.now(timezone.utc))


def get_connection(db_path: str) -> sqlite3.Connection:
    # isolation_level=None: no implicit transactions; writes use explicit BEGIN IMMEDIATE.
    # check_same_thread=False: FastAPI may run a request's dependency and handler on different
    # threadpool threads. The connection is still used by only one request at a time.
    conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


def init_db(db_path: str) -> None:
    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def get_db() -> Iterator[sqlite3.Connection]:
    """FastAPI dependency: one connection per request, always closed."""
    conn = get_connection(get_db_path())
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block of writes atomically.

    BEGIN IMMEDIATE takes the write lock up front, so a read-check-then-insert (e.g. the
    overdraft check) cannot interleave with another writer. Any exception rolls back.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
