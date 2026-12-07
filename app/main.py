"""FastAPI app: routes and exception handlers."""

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import AuthContext, get_auth, require_role
from app.db import get_db, get_db_path, init_db
from app.errors import ApiError
from app.ledger import record_transaction
from app.schemas import TransactionOut

DbConnection = Annotated[sqlite3.Connection, Depends(get_db)]
Writer = Annotated[AuthContext, Depends(require_role("writer"))]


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
