"""FastAPI app: routes and exception handlers."""

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Header, Path, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import AuthContext, get_auth, require_role
from app.db import get_db, get_db_path, init_db
from app.errors import ApiError
from app.ledger import (
    import_rows,
    list_client_transactions,
    record_transaction,
    reverse_transaction,
)
from app.schemas import ClientTransactionsOut, ImportRequest, ReverseRequest, TransactionOut

DbConnection = Annotated[sqlite3.Connection, Depends(get_db)]
Writer = Annotated[AuthContext, Depends(require_role("writer"))]
Reader = Annotated[AuthContext, Depends(require_role("reader", "writer"))]

# Ids outside SQLite's 64-bit INTEGER range would raise OverflowError (a 500) in the driver.
TransactionId = Annotated[int, Path(gt=0, le=2**63 - 1)]

MAX_IDEMPOTENCY_KEY_LENGTH = 255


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
