"""SQLite connection factory (schema, triggers and the transaction helper come later)."""

import os
import sqlite3

DEFAULT_DB_PATH = "ledger.db"
BUSY_TIMEOUT_MS = 5000


def get_db_path() -> str:
    return os.environ.get("LEDGER_DB", DEFAULT_DB_PATH)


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
