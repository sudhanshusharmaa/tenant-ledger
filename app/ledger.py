"""Business logic: validation, record, import, reverse, balance, summary, audit.

Every query that touches tenant data filters by firm_id, which comes from the caller's API key.
"""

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


def record_transaction(conn: sqlite3.Connection, auth: AuthContext, row: object) -> sqlite3.Row:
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
        })
    return get_transaction(conn, auth.firm_id, txn_id)


def get_transaction(conn: sqlite3.Connection, firm_id: int, txn_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT t.*, c.client_ref FROM transactions t JOIN clients c ON c.id = t.client_id"
        " WHERE t.firm_id = ? AND t.id = ?",
        (firm_id, txn_id),
    ).fetchone()
