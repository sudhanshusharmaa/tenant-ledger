"""Business logic: validation, record, import, reverse, balance, summary, audit.

Every query that touches tenant data filters by firm_id, which comes from the caller's API key.
"""

import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone

from app.auth import AuthContext
from app.db import to_utc_iso, utc_now_iso, write_transaction
from app.errors import ApiError
from app.money import CURRENCY_EXPONENTS, MoneyError, parse_amount, to_minor

REQUIRED_FIELDS = ("client_ref", "type", "amount", "currency", "occurred_at")
TRANSFER_REQUIRED_FIELDS = ("from_client_ref", "to_client_ref", "amount", "currency", "occurred_at")
ROW_TYPES = ("deposit", "withdrawal", "fee")  # transfers and reversals have their own endpoints
# Patterns are used with fullmatch(): with match(), "$" would also accept a trailing newline.
CLIENT_REF_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_EXTERNAL_ID_LENGTH = 128
MAX_IMPORT_ROWS = 1000
MAX_REASON_LENGTH = 500
MAX_SUMMARY_MONTHS = 36
AUDIT_ENTITIES = ("transaction", "transfer", "import_batch")
MONTH_PATTERN = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")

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


@dataclass(frozen=True)
class NewTransfer:
    from_client_ref: str
    to_client_ref: str
    amount_minor: int  # positive; transfer_out leg stores -amount, transfer_in leg +amount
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


class NotFound(ApiError):
    """Same response whether the row does not exist or belongs to another firm,
    so a caller cannot learn that another firm's id or client_ref exists."""

    def __init__(self, entity: str) -> None:
        super().__init__(404, "not_found", f"{entity} not found")


class CannotReverseReversal(ApiError):
    def __init__(self) -> None:
        super().__init__(422, "cannot_reverse_reversal", "a reversal cannot itself be reversed")


class CannotReverseTransferLeg(ApiError):
    def __init__(self) -> None:
        super().__init__(
            422,
            "cannot_reverse_transfer_leg",
            "reversing one leg would unbalance the transfer; post an opposite transfer instead",
        )


class AlreadyReversed(ApiError):
    def __init__(self, reversal_id: int | None) -> None:
        super().__init__(409, "already_reversed", {"reversed_by": reversal_id})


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
    if not isinstance(raw, str) or not DATE_PATTERN.fullmatch(raw):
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


def _is_valid_client_ref(value: object) -> bool:
    return isinstance(value, str) and CLIENT_REF_PATTERN.fullmatch(value) is not None


def _missing_and_present(
    row: dict, required_fields: tuple[str, ...]
) -> tuple[list[str], dict[str, object]]:
    missing = [f"missing_field:{name}" for name in required_fields if _is_missing(row.get(name))]
    present = {name: row.get(name) for name in required_fields if not _is_missing(row.get(name))}
    return missing, present


def _validate_money_fields(
    row: dict, present: dict[str, object]
) -> tuple[int | None, date | None, list[str]]:
    """Checks shared by single rows and transfers: currency, amount, occurred_at, external_id.
    Returns (amount_minor, occurred_at, error codes)."""
    errors = []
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
    return amount_minor, occurred_at, errors


def validate_row(row: object) -> tuple[NewTransaction | None, list[str]]:
    """Validate one input row. Returns (parsed row, []) or (None, [error codes])."""
    if not isinstance(row, dict):
        return None, ["invalid_row"]
    errors, present = _missing_and_present(row, REQUIRED_FIELDS)
    if "client_ref" in present and not _is_valid_client_ref(present["client_ref"]):
        errors.append("invalid_client_ref")
    if "type" in present and present["type"] not in ROW_TYPES:
        errors.append("invalid_type")
    amount_minor, occurred_at, money_errors = _validate_money_fields(row, present)
    errors.extend(money_errors)

    if errors:
        return None, errors
    return NewTransaction(
        client_ref=row["client_ref"],
        type=row["type"],
        amount_minor=amount_minor,
        currency=row["currency"],
        occurred_at=occurred_at,
        external_id=row.get("external_id"),
    ), []


def validate_transfer(body: object) -> tuple[NewTransfer | None, list[str]]:
    """Validate a transfer request. Returns (parsed transfer, []) or (None, [error codes])."""
    if not isinstance(body, dict):
        return None, ["invalid_row"]
    errors, present = _missing_and_present(body, TRANSFER_REQUIRED_FIELDS)
    for field in ("from_client_ref", "to_client_ref"):
        if field in present and not _is_valid_client_ref(present[field]):
            errors.append(f"invalid_client_ref:{field}")
    if body.get("from_client_ref") == body.get("to_client_ref") and "from_client_ref" in present:
        errors.append("same_client")
    amount_minor, occurred_at, money_errors = _validate_money_fields(body, present)
    errors.extend(money_errors)

    if errors:
        return None, errors
    return NewTransfer(
        from_client_ref=body["from_client_ref"],
        to_client_ref=body["to_client_ref"],
        amount_minor=amount_minor,
        currency=body["currency"],
        occurred_at=occurred_at,
        external_id=body.get("external_id"),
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


# Every transaction read goes through this: adds client_ref and, if the row has been
# reversed, the id of the reversal (reversed_by). Callers add the firm_id filter.
TRANSACTION_SELECT = (
    "SELECT t.*, c.client_ref, r.id AS reversed_by FROM transactions t"
    " JOIN clients c ON c.id = t.client_id"
    " LEFT JOIN transactions r ON r.reverses_id = t.id AND r.firm_id = t.firm_id"
)


def get_transaction(conn: sqlite3.Connection, firm_id: int, txn_id: int) -> sqlite3.Row | None:
    return conn.execute(
        f"{TRANSACTION_SELECT} WHERE t.firm_id = ? AND t.id = ?", (firm_id, txn_id)
    ).fetchone()


def get_client_id(conn: sqlite3.Connection, firm_id: int, client_ref: str) -> int:
    """Look up a client of the caller's firm; another firm's client is simply not found."""
    client = conn.execute(
        "SELECT id FROM clients WHERE firm_id = ? AND client_ref = ?", (firm_id, client_ref)
    ).fetchone()
    if client is None:
        raise NotFound("client")
    return client["id"]


def list_client_transactions(
    conn: sqlite3.Connection, firm_id: int, client_ref: str
) -> list[sqlite3.Row]:
    return conn.execute(
        f"{TRANSACTION_SELECT} WHERE t.firm_id = ? AND t.client_id = ?"
        " ORDER BY t.occurred_at, t.id",
        (firm_id, get_client_id(conn, firm_id, client_ref)),
    ).fetchall()


def get_balances(
    conn: sqlite3.Connection,
    firm_id: int,
    client_ref: str,
    as_of: date,
    known_at: datetime | None = None,
) -> list[sqlite3.Row]:
    """Balance per currency of everything that occurred on or before as_of.

    known_at (optional) also hides rows recorded after that moment, which reproduces the
    balance as it was reported at the time, before later corrections were entered.
    """
    known_at_text = None
    if known_at is not None:
        if known_at.tzinfo is None:
            raise ValidationFailed(["invalid_known_at"])
        try:
            known_at_text = to_utc_iso(known_at)
        except OverflowError:  # e.g. 0001-01-01T00:00+01:00 is before year 1 in UTC
            raise ValidationFailed(["invalid_known_at"]) from None
    return conn.execute(
        "SELECT currency, SUM(amount_minor) AS balance_minor FROM transactions"
        " WHERE firm_id = ? AND client_id = ? AND occurred_at <= ?"
        " AND (? IS NULL OR recorded_at <= ?)"
        " GROUP BY currency ORDER BY currency",
        (
            firm_id, get_client_id(conn, firm_id, client_ref), as_of.isoformat(),
            known_at_text, known_at_text,
        ),
    ).fetchall()


def _parse_month(value: str, field: str) -> tuple[int, int]:
    match = MONTH_PATTERN.fullmatch(value)
    if match is None:
        raise ValidationFailed([f"invalid_month:{field}"])
    return int(match.group(1)), int(match.group(2))


def _month_range(from_month: str, to_month: str) -> tuple[str, str]:
    """Validate YYYY-MM bounds; return [first day of from, first day after to) as dates."""
    from_year, from_mon = _parse_month(from_month, "from")
    to_year, to_mon = _parse_month(to_month, "to")
    month_count = (to_year * 12 + to_mon) - (from_year * 12 + from_mon) + 1
    if month_count < 1:
        raise ValidationFailed(["invalid_range"])
    if month_count > MAX_SUMMARY_MONTHS:
        raise ValidationFailed(["range_too_long"])
    end_year, end_mon = (to_year + 1, 1) if to_mon == 12 else (to_year, to_mon + 1)
    return f"{from_year:04d}-{from_mon:02d}-01", f"{end_year:04d}-{end_mon:02d}-01"


def monthly_summary(
    conn: sqlite3.Connection, firm_id: int, client_ref: str, from_month: str, to_month: str
) -> list[sqlite3.Row]:
    """One query: per month and currency, inflows / outflows / fees as positive numbers,
    reversals and net as signed sums. A reversal keeps its original's occurred_at, so it
    lands in the same month as the transaction it corrects."""
    start, end = _month_range(from_month, to_month)
    return conn.execute(
        "SELECT strftime('%Y-%m', occurred_at) AS month, currency,"
        " SUM(CASE WHEN type IN ('deposit', 'transfer_in') THEN amount_minor ELSE 0 END)"
        "   AS inflows_minor,"
        " SUM(CASE WHEN type IN ('withdrawal', 'transfer_out') THEN -amount_minor ELSE 0 END)"
        "   AS outflows_minor,"
        " SUM(CASE WHEN type = 'fee' THEN -amount_minor ELSE 0 END) AS fees_minor,"
        " SUM(CASE WHEN type = 'reversal' THEN amount_minor ELSE 0 END) AS reversals_minor,"
        " SUM(amount_minor) AS net_minor"
        " FROM transactions"
        # A date range (not strftime in WHERE) so the (firm_id, client_id, ...) index is used.
        " WHERE firm_id = ? AND client_id = ? AND occurred_at >= ? AND occurred_at < ?"
        " GROUP BY month, currency ORDER BY month, currency",
        (firm_id, get_client_id(conn, firm_id, client_ref), start, end),
    ).fetchall()


def _validate_reason(reason: object) -> str:
    if _is_missing(reason):
        raise ValidationFailed(["missing_field:reason"])
    if not isinstance(reason, str) or len(reason) > MAX_REASON_LENGTH:
        raise ValidationFailed(["invalid_reason"])
    return reason.strip()


def _find_reversal_of(conn: sqlite3.Connection, firm_id: int, txn_id: int) -> int | None:
    row = conn.execute(
        "SELECT id FROM transactions WHERE firm_id = ? AND reverses_id = ?", (firm_id, txn_id)
    ).fetchone()
    return row["id"] if row else None


def _insert_reversal(
    conn: sqlite3.Connection, auth: AuthContext, original: sqlite3.Row, reason: str
) -> int:
    try:
        return conn.execute(
            "INSERT INTO transactions (firm_id, client_id, type, amount_minor, currency,"
            " occurred_at, recorded_at, reverses_id, reason, created_by)"
            " VALUES (?, ?, 'reversal', ?, ?, ?, ?, ?, ?, ?)",
            (
                auth.firm_id, original["client_id"], -original["amount_minor"],
                original["currency"], original["occurred_at"], utc_now_iso(), original["id"],
                reason, auth.actor,
            ),
        ).lastrowid
    except sqlite3.IntegrityError as exc:
        # Final guard: UNIQUE(reverses_id) holds even if the check before it were bypassed.
        if "transactions.reverses_id" in str(exc):
            raise AlreadyReversed(None) from exc
        raise


def reverse_transaction(
    conn: sqlite3.Connection, auth: AuthContext, txn_id: int, reason: object
) -> sqlite3.Row:
    """Correct a transaction by appending its opposite; the original row is never changed.

    The reversal keeps the original's occurred_at, so balances as of past dates are corrected
    too, while recorded_at shows when the correction was made.
    """
    reason = _validate_reason(reason)
    with write_transaction(conn):
        original = conn.execute(
            "SELECT t.*, c.client_ref FROM transactions t JOIN clients c ON c.id = t.client_id"
            " WHERE t.firm_id = ? AND t.id = ?",
            (auth.firm_id, txn_id),
        ).fetchone()
        if original is None:
            raise NotFound("transaction")
        if original["type"] == "reversal":
            raise CannotReverseReversal()
        if original["transfer_id"] is not None:
            raise CannotReverseTransferLeg()
        existing_reversal_id = _find_reversal_of(conn, auth.firm_id, txn_id)
        if existing_reversal_id is not None:
            raise AlreadyReversed(existing_reversal_id)

        signed = -original["amount_minor"]
        if signed < 0:  # reversing an inflow takes money out
            balance = current_balance_minor(
                conn, auth.firm_id, original["client_id"], original["currency"]
            )
            if balance + signed < 0:
                raise InsufficientFunds()

        reversal_id = _insert_reversal(conn, auth, original, reason)
        write_audit(conn, auth, "transaction.reverse", "transaction", reversal_id, {
            "reverses_id": txn_id, "reason": reason, "client_ref": original["client_ref"],
            "amount_minor": signed, "currency": original["currency"],
        })
    return get_transaction(conn, auth.firm_id, reversal_id)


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


def _insert_transfer_leg(
    conn: sqlite3.Connection,
    auth: AuthContext,
    client_id: int,
    leg_type: str,
    transfer: NewTransfer,
    transfer_id: str,
    external_id: str | None,
) -> int:
    return conn.execute(
        "INSERT INTO transactions (firm_id, client_id, type, amount_minor, currency,"
        " occurred_at, recorded_at, external_id, transfer_id, created_by)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            auth.firm_id, client_id, leg_type, SIGN_BY_TYPE[leg_type] * transfer.amount_minor,
            transfer.currency, transfer.occurred_at.isoformat(), utc_now_iso(), external_id,
            transfer_id, auth.actor,
        ),
    ).lastrowid


def record_transfer(
    conn: sqlite3.Connection, auth: AuthContext, body: object
) -> tuple[str, sqlite3.Row, sqlite3.Row]:
    """Move money between two clients of the caller's firm.

    Both legs and the audit row are written in ONE write transaction: either the whole
    transfer exists or none of it does. Returns (transfer_id, out leg, in leg).
    Both clients must already exist; a typo in to_client_ref must not create a new client.
    """
    transfer, errors = validate_transfer(body)
    if errors:
        raise ValidationFailed(errors)

    with write_transaction(conn):
        if transfer.external_id is not None:
            existing_id = _find_by_external_id(conn, auth.firm_id, transfer.external_id)
            if existing_id is not None:
                raise DuplicateTransaction(transfer.external_id, existing_id)
        from_client_id = get_client_id(conn, auth.firm_id, transfer.from_client_ref)
        to_client_id = get_client_id(conn, auth.firm_id, transfer.to_client_ref)

        balance = current_balance_minor(conn, auth.firm_id, from_client_id, transfer.currency)
        if balance - transfer.amount_minor < 0:
            raise InsufficientFunds()

        transfer_id = str(uuid.uuid4())
        # external_id is UNIQUE per firm, so it is stored on the out leg only.
        out_id = _insert_transfer_leg(
            conn, auth, from_client_id, "transfer_out", transfer, transfer_id, transfer.external_id
        )
        in_id = _insert_transfer_leg(
            conn, auth, to_client_id, "transfer_in", transfer, transfer_id, None
        )
        write_audit(conn, auth, "transfer.create", "transfer", transfer_id, {
            "from_client_ref": transfer.from_client_ref, "to_client_ref": transfer.to_client_ref,
            "amount_minor": transfer.amount_minor, "currency": transfer.currency,
            "occurred_at": transfer.occurred_at.isoformat(), "external_id": transfer.external_id,
            "transfer_out_id": out_id, "transfer_in_id": in_id,
        })
    return (
        transfer_id,
        get_transaction(conn, auth.firm_id, out_id),
        get_transaction(conn, auth.firm_id, in_id),
    )


def get_support_view(conn: sqlite3.Connection, firm_id: int, client_ref: str) -> dict:
    """Minimal account view for support staff: current balances, how many transactions and
    the date of the latest one. Deliberately no individual amounts and no external_ids."""
    client_id = get_client_id(conn, firm_id, client_ref)
    activity = conn.execute(
        "SELECT COUNT(*) AS transaction_count, MAX(occurred_at) AS last_activity_date"
        " FROM transactions WHERE firm_id = ? AND client_id = ?",
        (firm_id, client_id),
    ).fetchone()
    balances = conn.execute(
        "SELECT currency, SUM(amount_minor) AS balance_minor FROM transactions"
        " WHERE firm_id = ? AND client_id = ? GROUP BY currency ORDER BY currency",
        (firm_id, client_id),
    ).fetchall()
    return {
        "balances": balances,
        "transaction_count": activity["transaction_count"],
        "last_activity_date": activity["last_activity_date"],
    }


def list_audit_entries(
    conn: sqlite3.Connection,
    firm_id: int,
    entity: str | None,
    entity_id: str | None,
    limit: int,
) -> list[sqlite3.Row]:
    """Who changed what, and when: the caller's firm's audit rows, newest first.
    Optional filters narrow it to one kind of entity and/or one entity id."""
    if entity is not None and entity not in AUDIT_ENTITIES:
        raise ValidationFailed(["invalid_entity"])
    return conn.execute(
        "SELECT id, actor, action, entity, entity_id, details_json, at FROM audit_log"
        " WHERE firm_id = ? AND (? IS NULL OR entity = ?) AND (? IS NULL OR entity_id = ?)"
        " ORDER BY at DESC, id DESC LIMIT ?",
        (firm_id, entity, entity, entity_id, entity_id, limit),
    ).fetchall()
