"""FastAPI app: routes and exception handlers."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from app.auth import AuthContext, get_auth
from app.db import get_db_path, init_db
from app.errors import ApiError


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    init_db(get_db_path())
    yield


app = FastAPI(title="Tenant Ledger", lifespan=lifespan)


@app.exception_handler(ApiError)
async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code, content={"error": exc.error, "detail": exc.detail}
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/me")
def who_am_i(auth: Annotated[AuthContext, Depends(get_auth)]) -> dict[str, object]:
    """Show which firm and role the caller's key maps to (any valid key)."""
    return {"firm_id": auth.firm_id, "role": auth.role, "actor": auth.actor}
