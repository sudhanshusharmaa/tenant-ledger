"""Business logic: validation, record, import, reverse, balance, summary, audit.

Every query that touches tenant data filters by firm_id, which comes from the caller's API key.
"""

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone

from app.auth import AuthContext
from app.db import utc_now_iso, write_transaction
from app.errors import ApiError
from app.money import CURRENCY_EXPONENTS, MoneyError, parse_amount, to_minor

REQUIRED_FIELDS = ("client_ref", "type", "amount", "currency", "occurred_at")
ROW_TYPES = ("deposit", "withdrawal", "fee")  # transfers and reversals have their own endpoints
CLIENT_REF_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_EXTERNAL_ID_LENGTH = 128
MAX_IMPORT_ROWS = 1000

# The sign of a stored amount comes from its type, never from the input.
SIGN_BY_TYPE = {"deposit": 1, "transfer_in": 1, "withdrawal": -1, "fee": -1, "transfer_out": -1}


@dataclass(frozen=True)
class NewTransaction:
    client_ref: str
    type: str
    amount_minor: int  # always positive here; the sign is applied when recording
    currency: str
    occurred_at: date
    external_id: str | None


class ValidationFailed(ApiError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__(422, "validation_failed", errors)
        self.errors = errors


class InsufficientFunds(ApiError):
    def __init__(self) -> None:
        super().__init__(422, "insufficient_funds", "balance in this currency would go negative")


class DuplicateTransaction(ApiError):
    def __init__(self, external_id: str, existing_id: int) -> None:
        super().__init__(
            409, "duplicate", {"external_id": external_id, "transaction_id": existing_id}
        )
        self.existing_id = existing_id


class TooManyRows(ApiError):
    def __init__(self, row_count: int) -> None:
        super().__init__(413, "too_many_rows", f"{row_count} rows; the maximum is {MAX_IMPORT_ROWS}")


class IdempotencyKeyReused(ApiError):
    def __init__(self) -> None:
        super().__init__(
            409, "idempotency_key_reused", "this Idempotency-Key was used with a different body"
        )


class ImportInProgress(ApiError):
    def __init__(self) -> None:
        super().__init__(
            409, "import_in_progress", "an import with this Idempotency-Key has not finished"
        )


def _is_missing(value: object) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def _is_known_currency(value: object) -> bool:
    return isinstance(value, str) and value in CURRENCY_EXPONENTS


def _parse_occurred_at(raw: object) -> tuple[date | None, str | None]:
    """Return (date, None) or (None, error_code)."""
    if not isinstance(raw, str) or not DATE_PATTERN.match(raw):
        return None, "invalid_date"
    try:
        occurred_at = date.fromisoformat(raw)
    except ValueError:  # e.g. 2026-02-30
        return None, "invalid_date"
    if occurred_at > datetime.now(timezone.utc).date():
        return None, "future_date"
    return occurred_at, None


def _parse_amount_minor(raw: object, currency: object) -> tuple[int | None, str | None]:
    """Return (positive minor units, None) or (None, error_code).

    Decimal places can only be checked against a known currency, so for an unknown
    currency only the amount's format is checked (unknown_currency is reported separately).
    """
    try:
        amount = parse_amount(raw)
        if not _is_known_currency(currency):
            return None, None
        return to_minor(amount, currency), None
    except MoneyError as exc:
        return None, exc.code


def validate_row(row: object) -> tuple[NewTransaction | None, list[str]]:
    """Validate one input row. Returns (parsed row, []) or (None, [error codes])."""
    if not isinstance(row, dict):
        return None, ["invalid_row"]
    errors = [f"missing_field:{name}" for name in REQUIRED_FIELDS if _is_missing(row.get(name))]
    present = {name: row.get(name) for name in REQUIRED_FIELDS if not _is_missing(row.get(name))}

    if "client_ref" in present and not (
        isinstance(present["client_ref"], str) and CLIENT_REF_PATTERN.match(present["client_ref"])
    ):
        errors.append("invalid_client_ref")
    if "type" in present and present["type"] not in ROW_TYPES:
        errors.append("invalid_type")
    if "currency" in present and not _is_known_currency(present["currency"]):
        errors.append("unknown_currency")

    amount_minor = None
    if "amount" in present:
        amount_minor, amount_error = _parse_amount_minor(present["amount"], row.get("currency"))
        if amount_error:
            errors.append(amount_error)

    occurred_at = None
    if "occurred_at" in present:
        occurred_at, date_error = _parse_occurred_at(present["occurred_at"])
        if date_error:
            errors.append(date_error)

    external_id = row.get("external_id")
    if external_id is not None and not (
        isinstance(external_id, str) and 0 < len(external_id) <= MAX_EXTERNAL_ID_LENGTH
    ):
        errors.append("invalid_external_id")

    if errors:
        return None, errors
    return NewTransaction(
        client_ref=row["client_ref"],
        type=row["type"],
        amount_minor=amount_minor,
        currency=row["currency"],
        occurred_at=occurred_at,
        external_id=external_id,
    ), []


def get_or_create_client(conn: sqlite3.Connection, firm_id: int, client_ref: str) -> int:
    conn.execute(
        "INSERT INTO clients (firm_id, client_ref, created_at) VALUES (?, ?, ?)"
        " ON CONFLICT (firm_id, client_ref) DO NOTHING",
        (firm_id, client_ref, utc_now_iso()),
    )
    row = conn.execute(
        "SELECT id FROM clients WHERE firm_id = ? AND client_ref = ?", (firm_id, client_ref)
    ).fetchone()
    return row["id"]


def current_balance_minor(
    conn: sqlite3.Connection, firm_id: int, client_id: int, currency: str
) -> int:
    """Balance including every recorded row, whatever its occurred_at date."""
    row = conn.execute(
        "SELECT COALESCE(SUM(amount_minor), 0) AS balance FROM transactions"
        " WHERE firm_id = ? AND client_id = ? AND currency = ?",
        (firm_id, client_id, currency),
    ).fetchone()
    return row["balance"]


def write_audit(
    conn: sqlite3.Connection,
    auth: AuthContext,
    action: str,
    entity: str,
    entity_id: int | str,
    details: dict,
) -> None:
    """Append an audit row. Call inside the same write_transaction as the change it records."""
    conn.execute(
        "INSERT INTO audit_log (firm_id, actor, action, entity, entity_id, details_json, at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            auth.firm_id,
            auth.actor,
            action,
            entity,
            str(entity_id),
            json.dumps(details, sort_keys=True),
            utc_now_iso(),
        ),
    )


def _find_by_external_id(conn: sqlite3.Connection, firm_id: int, external_id: str) -> int | None:
    row = conn.execute(
        "SELECT id FROM transactions WHERE firm_id = ? AND external_id = ?", (firm_id, external_id)
    ).fetchone()
    return row["id"] if row else None


def _has_similar_transaction(
    conn: sqlite3.Connection, firm_id: int, client_id: int, txn: NewTransaction, signed: int
) -> bool:
    row = conn.execute(
        "SELECT 1 FROM transactions WHERE firm_id = ? AND client_id = ? AND type = ?"
        " AND amount_minor = ? AND currency = ? AND occurred_at = ? LIMIT 1",
        (firm_id, client_id, txn.type, signed, txn.currency, txn.occurred_at.isoformat()),
    ).fetchone()
    return row is not None


def record_transaction(
    conn: sqlite3.Connection,
    auth: AuthContext,
    row: object,
    import_batch_id: int | None = None,
) -> sqlite3.Row:
    """Validate and record one deposit/withdrawal/fee atomically, with its audit row.

    Raises ValidationFailed, DuplicateTransaction or InsufficientFunds; nothing is written then.
    """
    txn, errors = validate_row(row)
    if errors:
        raise ValidationFailed(errors)

    with write_transaction(conn):
        if txn.external_id is not None:
            existing_id = _find_by_external_id(conn, auth.firm_id, txn.external_id)
            if existing_id is not None:
                raise DuplicateTransaction(txn.external_id, existing_id)

        client_id = get_or_create_client(conn, auth.firm_id, txn.client_ref)
        signed = SIGN_BY_TYPE[txn.type] * txn.amount_minor
        if signed < 0:
            balance = current_balance_minor(conn, auth.firm_id, client_id, txn.currency)
            if balance + signed < 0:
                raise InsufficientFunds()

        possible_duplicate = txn.external_id is None and _has_similar_transaction(
            conn, auth.firm_id, client_id, txn, signed
        )
        txn_id = conn.execute(
            "INSERT INTO transactions (firm_id, client_id, type, amount_minor, currency,"
            " occurred_at, recorded_at, external_id, possible_duplicate, created_by)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                auth.firm_id, client_id, txn.type, signed, txn.currency,
                txn.occurred_at.isoformat(), utc_now_iso(), txn.external_id,
                int(possible_duplicate), auth.actor,
            ),
        ).lastrowid
        write_audit(conn, auth, "transaction.create", "transaction", txn_id, {
            "client_ref": txn.client_ref, "type": txn.type, "amount_minor": signed,
            "currency": txn.currency, "occurred_at": txn.occurred_at.isoformat(),
            "external_id": txn.external_id, "possible_duplicate": possible_duplicate,
            "import_batch_id": import_batch_id,
        })
    return get_transaction(conn, auth.firm_id, txn_id)


def get_transaction(conn: sqlite3.Connection, firm_id: int, txn_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT t.*, c.client_ref FROM transactions t JOIN clients c ON c.id = t.client_id"
        " WHERE t.firm_id = ? AND t.id = ?",
        (firm_id, txn_id),
    ).fetchone()


def import_request_hash(rows: list) -> str:
    """sha256 of the body as canonical JSON (sorted keys, no whitespace)."""
    canonical = json.dumps({"rows": rows}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _claim_import_batch(
    conn: sqlite3.Connection, auth: AuthContext, idempotency_key: str, request_hash: str
) -> tuple[int, dict | None]:
    """Return (batch_id, stored result) for a finished earlier import with the same key and
    body, or (new batch_id, None) after claiming the key. BEGIN IMMEDIATE makes the
    check-then-insert atomic, so two concurrent requests cannot both claim the same key."""
    with write_transaction(conn):
        existing = conn.execute(
            "SELECT id, request_hash, result_json FROM import_batches"
            " WHERE firm_id = ? AND idempotency_key = ?",
            (auth.firm_id, idempotency_key),
        ).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise IdempotencyKeyReused()
            if existing["result_json"] is None:
                raise ImportInProgress()
            return existing["id"], json.loads(existing["result_json"])

        batch_id = conn.execute(
            "INSERT INTO import_batches"
            " (firm_id, idempotency_key, request_hash, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (auth.firm_id, idempotency_key, request_hash, auth.actor, utc_now_iso()),
        ).lastrowid
    return batch_id, None


def _import_one_row(
    conn: sqlite3.Connection, auth: AuthContext, index: int, row: object, batch_id: int
) -> dict:
    """Record one row in its own write transaction and describe the outcome."""
    try:
        txn = record_transaction(conn, auth, row, import_batch_id=batch_id)
    except ValidationFailed as exc:
        return {"index": index, "status": "rejected", "errors": exc.errors}
    except InsufficientFunds:
        return {"index": index, "status": "rejected", "errors": ["insufficient_funds"]}
    except DuplicateTransaction as exc:
        # transaction_id points at the row that already holds this external_id.
        return {"index": index, "status": "duplicate", "transaction_id": exc.existing_id}
    return {
        "index": index,
        "status": "accepted",
        "transaction_id": txn["id"],
        "possible_duplicate": bool(txn["possible_duplicate"]),
    }


def _finish_import_batch(
    conn: sqlite3.Connection, auth: AuthContext, batch_id: int, idempotency_key: str, result: dict
) -> None:
    with write_transaction(conn):
        conn.execute(
            "UPDATE import_batches SET result_json = ? WHERE id = ? AND firm_id = ?",
            (json.dumps(result), batch_id, auth.firm_id),
        )
        write_audit(conn, auth, "import", "import_batch", batch_id, {
            "idempotency_key": idempotency_key,
            "rows": len(result["rows"]),
            "accepted": result["accepted"],
            "rejected": result["rejected"],
            "duplicates": result["duplicates"],
        })


def import_rows(
    conn: sqlite3.Connection, auth: AuthContext, idempotency_key: str, rows: list
) -> dict:
    """Import rows one by one; a bad row never blocks the others.

    Re-sending the same body with the same Idempotency-Key returns the stored result and
    inserts nothing; the same key with a different body raises IdempotencyKeyReused.
    """
    if len(rows) > MAX_IMPORT_ROWS:
        raise TooManyRows(len(rows))

    batch_id, stored_result = _claim_import_batch(
        conn, auth, idempotency_key, import_request_hash(rows)
    )
    if stored_result is not None:
        return stored_result

    row_results = [
        _import_one_row(conn, auth, index, row, batch_id) for index, row in enumerate(rows)
    ]
    statuses = [row_result["status"] for row_result in row_results]
    result = {
        "batch_id": batch_id,
        "accepted": statuses.count("accepted"),
        "rejected": statuses.count("rejected"),
        "duplicates": statuses.count("duplicate"),
        "rows": row_results,
    }
    _finish_import_batch(conn, auth, batch_id, idempotency_key, result)
    return result
