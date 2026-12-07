import sqlite3

import pytest

from app.db import get_connection, utc_now_iso, write_transaction


def _insert_firm(db, name):
    return db.execute(
        "INSERT INTO firms (name, created_at) VALUES (?, ?)", (name, utc_now_iso())
    ).lastrowid


def _insert_client(db, firm_id, client_ref="C-1"):
    return db.execute(
        "INSERT INTO clients (firm_id, client_ref, created_at) VALUES (?, ?, ?)",
        (firm_id, client_ref, utc_now_iso()),
    ).lastrowid


def _insert_transaction(
    db, firm_id, client_id, type_="deposit", amount_minor=1000, reverses_id=None, reason=None
):
    return db.execute(
        "INSERT INTO transactions (firm_id, client_id, type, amount_minor, currency, occurred_at,"
        " recorded_at, reverses_id, reason, created_by) VALUES (?, ?, ?, ?, 'USD', '2026-01-15',"
        " ?, ?, ?, 'test')",
        (firm_id, client_id, type_, amount_minor, utc_now_iso(), reverses_id, reason),
    ).lastrowid


def _insert_audit_row(db, firm_id):
    return db.execute(
        "INSERT INTO audit_log (firm_id, actor, action, entity, entity_id, details_json, at)"
        " VALUES (?, 'test', 'create', 'transaction', '1', '{}', ?)",
        (firm_id, utc_now_iso()),
    ).lastrowid


@pytest.fixture
def firm_and_client(db):
    firm_id = _insert_firm(db, "Firm X")
    return firm_id, _insert_client(db, firm_id)


def test_connection_applies_required_pragmas(tmp_path):
    conn = get_connection(str(tmp_path / "pragmas.db"))
    try:
        assert conn.isolation_level is None
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE transactions SET amount_minor = 999999 WHERE id = ?",
        "DELETE FROM transactions WHERE id = ?",
    ],
)
def test_transactions_cannot_be_updated_or_deleted(db, firm_and_client, statement):
    firm_id, client_id = firm_and_client
    txn_id = _insert_transaction(db, firm_id, client_id)

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute(statement, (txn_id,))

    row = db.execute("SELECT amount_minor FROM transactions WHERE id = ?", (txn_id,)).fetchone()
    assert row["amount_minor"] == 1000


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_log SET actor = 'someone-else' WHERE id = ?",
        "DELETE FROM audit_log WHERE id = ?",
    ],
)
def test_audit_log_cannot_be_updated_or_deleted(db, firm_and_client, statement):
    firm_id, _ = firm_and_client
    audit_id = _insert_audit_row(db, firm_id)

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute(statement, (audit_id,))


@pytest.mark.parametrize(
    ("type_", "amount_minor"),
    [("deposit", -100), ("withdrawal", 100), ("fee", 100), ("deposit", 0)],
)
def test_amount_sign_must_match_type(db, firm_and_client, type_, amount_minor):
    firm_id, client_id = firm_and_client

    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _insert_transaction(db, firm_id, client_id, type_=type_, amount_minor=amount_minor)


def test_transaction_cannot_reference_another_firms_client(db, firm_and_client):
    _, client_of_x = firm_and_client
    other_firm_id = _insert_firm(db, "Firm Y")

    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        _insert_transaction(db, other_firm_id, client_of_x)


def test_transaction_can_be_reversed_only_once(db, firm_and_client):
    firm_id, client_id = firm_and_client
    original_id = _insert_transaction(db, firm_id, client_id)
    _insert_transaction(
        db, firm_id, client_id, "reversal", -1000, reverses_id=original_id, reason="typo"
    )

    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _insert_transaction(
            db, firm_id, client_id, "reversal", -1000, reverses_id=original_id, reason="again"
        )


def test_write_transaction_commits_on_success(db):
    with write_transaction(db):
        _insert_firm(db, "Committed Firm")

    assert db.execute("SELECT COUNT(*) FROM firms").fetchone()[0] == 1


def test_write_transaction_rolls_back_on_error(db):
    with pytest.raises(RuntimeError):
        with write_transaction(db):
            _insert_firm(db, "Rolled Back Firm")
            raise RuntimeError("boom")

    assert db.execute("SELECT COUNT(*) FROM firms").fetchone()[0] == 0
    assert not db.in_transaction
