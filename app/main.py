"""FastAPI app: routes and exception handlers."""

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Header, Path, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import AuthContext, get_auth, require_role
from app.db import get_db, get_db_path, init_db
from app.errors import ApiError
from app.ledger import (
    get_balances,
    get_support_view,
    import_rows,
    list_audit_entries,
    list_client_transactions,
    monthly_summary,
    record_transaction,
    record_transfer,
    reverse_transaction,
)
from app.money import from_minor
from app.schemas import (
    AuditEntryOut,
    AuditLogOut,
    BalanceOut,
    ClientTransactionsOut,
    CurrencyAmount,
    ImportRequest,
    MonthSummary,
    ReverseRequest,
    SummaryOut,
    SupportViewOut,
    TransactionOut,
    TransferOut,
)

DbConnection = Annotated[sqlite3.Connection, Depends(get_db)]
Writer = Annotated[AuthContext, Depends(require_role("writer"))]
# Role decision: support may call ONLY /me and the support view. Transaction lists, balances
# (incl. history via as_of / known_at), summaries and all writes are reader/writer or writer.
Reader = Annotated[AuthContext, Depends(require_role("reader", "writer"))]
AnyRole = Annotated[AuthContext, Depends(require_role("support", "reader", "writer"))]

# Ids outside SQLite's 64-bit INTEGER range would raise OverflowError (a 500) in the driver.
TransactionId = Annotated[int, Path(gt=0, le=2**63 - 1)]

MAX_IDEMPOTENCY_KEY_LENGTH = 255
MAX_AUDIT_LIMIT = 500


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db(get_db_path())
    yield


app = FastAPI(title="Tenant Ledger", lifespan=lifespan)


def _error_response(status_code: int, error: str, detail: object) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": error, "detail": detail})


@app.exception_handler(ApiError)
async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
    return _error_response(exc.status_code, exc.error, exc.detail)


@app.exception_handler(RequestValidationError)
async def handle_request_validation_error(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    # Malformed JSON or a body of the wrong shape (e.g. a list instead of an object).
    return _error_response(422, "invalid_request", jsonable_encoder(exc.errors()))


@app.exception_handler(StarletteHTTPException)
async def handle_http_exception(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    # Framework errors such as unknown route (404) or wrong method (405).
    error = HTTPStatus(exc.status_code).phrase.lower().replace(" ", "_")
    return _error_response(exc.status_code, error, exc.detail)


@app.exception_handler(Exception)
async def handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
    """Last resort: keep the error shape and never leak internals. Starlette re-raises the
    exception after this response, so the server still logs the full traceback."""
    if isinstance(exc, sqlite3.OperationalError) and "database is locked" in str(exc):
        # The write lock stayed busy longer than busy_timeout: safe for the client to retry.
        return _error_response(503, "database_busy", "the ledger is busy, please retry")
    return _error_response(500, "internal_error", "unexpected error")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/me")
def who_am_i(auth: Annotated[AuthContext, Depends(get_auth)]) -> dict[str, object]:
    """Show which firm and role the caller's key maps to (any valid key)."""
    return {"firm_id": auth.firm_id, "role": auth.role, "actor": auth.actor}


@app.post("/transactions", status_code=201)
def create_transaction(
    auth: Writer, conn: DbConnection, row: Annotated[dict[str, Any], Body()]
) -> TransactionOut:
    """Record one deposit, withdrawal or fee. The body is validated by ledger.validate_row so
    that this endpoint and bulk imports report the same error codes."""
    return TransactionOut.from_row(record_transaction(conn, auth, row))


@app.post("/imports")
def create_import(
    auth: Writer,
    conn: DbConnection,
    body: ImportRequest,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> dict[str, Any]:
    """Bulk import. Each row is recorded on its own, so bad rows never block good ones.

    Always 200: a replay with the same Idempotency-Key and body returns the stored result
    unchanged, so a client that retries after a timeout sees exactly the same response.
    """
    if idempotency_key is None or idempotency_key.strip() == "":
        raise ApiError(400, "missing_idempotency_key", "the Idempotency-Key header is required")
    if len(idempotency_key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        raise ApiError(
            400,
            "invalid_idempotency_key",
            f"Idempotency-Key must be at most {MAX_IDEMPOTENCY_KEY_LENGTH} characters",
        )
    return import_rows(conn, auth, idempotency_key, body.rows)


@app.post("/transactions/{txn_id}/reverse", status_code=201)
def reverse(
    auth: Writer, conn: DbConnection, txn_id: TransactionId, body: ReverseRequest
) -> TransactionOut:
    """Correct a transaction by appending a reversal. History is never rewritten."""
    return TransactionOut.from_row(reverse_transaction(conn, auth, txn_id, body.reason))


@app.get("/clients/{client_ref}/transactions")
def client_transactions(auth: Reader, conn: DbConnection, client_ref: str) -> ClientTransactionsOut:
    rows = list_client_transactions(conn, auth.firm_id, client_ref)
    return ClientTransactionsOut(
        client_ref=client_ref, transactions=[TransactionOut.from_row(row) for row in rows]
    )


@app.get("/clients/{client_ref}/balance")
def client_balance(
    auth: Reader,
    conn: DbConnection,
    client_ref: str,
    as_of: date | None = None,
    known_at: datetime | None = None,
) -> BalanceOut:
    """Balance per currency as of a date (default: today, UTC). Currencies are never summed."""
    as_of = as_of or datetime.now(timezone.utc).date()
    rows = get_balances(conn, auth.firm_id, client_ref, as_of, known_at)
    return BalanceOut(
        client_ref=client_ref,
        as_of=as_of.isoformat(),
        known_at=known_at.isoformat() if known_at else None,
        balances=[
            CurrencyAmount(
                currency=row["currency"], amount=from_minor(row["balance_minor"], row["currency"])
            )
            for row in rows
        ],
    )


@app.get("/clients/{client_ref}/summary", response_model_by_alias=True)
def client_summary(
    auth: Reader,
    conn: DbConnection,
    client_ref: str,
    from_month: Annotated[str, Query(alias="from")],
    to_month: Annotated[str, Query(alias="to")],
) -> SummaryOut:
    """Monthly inflows, outflows, fees, reversals and net change per currency (YYYY-MM)."""
    rows = monthly_summary(conn, auth.firm_id, client_ref, from_month, to_month)
    return SummaryOut(
        client_ref=client_ref,
        from_month=from_month,
        to_month=to_month,
        months=[MonthSummary.from_row(row) for row in rows],
    )


@app.post("/transfers", status_code=201)
def create_transfer(
    auth: Writer, conn: DbConnection, body: Annotated[dict[str, Any], Body()]
) -> TransferOut:
    """Move money between two clients of the caller's firm; both legs or neither."""
    transfer_id, out_leg, in_leg = record_transfer(conn, auth, body)
    return TransferOut(
        transfer_id=transfer_id,
        transfer_out=TransactionOut.from_row(out_leg),
        transfer_in=TransactionOut.from_row(in_leg),
    )


@app.get("/clients/{client_ref}/support-view")
def support_view(auth: AnyRole, conn: DbConnection, client_ref: str) -> SupportViewOut:
    view = get_support_view(conn, auth.firm_id, client_ref)
    return SupportViewOut(
        client_ref=client_ref,
        balances=[
            CurrencyAmount(
                currency=row["currency"], amount=from_minor(row["balance_minor"], row["currency"])
            )
            for row in view["balances"]
        ],
        transaction_count=view["transaction_count"],
        last_activity_date=view["last_activity_date"],
    )


@app.get("/audit")
def audit_log(
    auth: Reader,
    conn: DbConnection,
    entity: str | None = None,
    entity_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_AUDIT_LIMIT)] = 100,
) -> AuditLogOut:
    """Compliance view: who changed what, and when, for the caller's firm only."""
    rows = list_audit_entries(conn, auth.firm_id, entity, entity_id, limit)
    return AuditLogOut(entries=[AuditEntryOut.from_row(row) for row in rows])
