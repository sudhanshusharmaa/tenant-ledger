"""API key -> AuthContext(firm_id, role, actor) dependency and role checks.

The firm_id a request acts for comes ONLY from its API key, never from the request itself.
"""

import hashlib
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header

from app.db import get_db, utc_now_iso, write_transaction
from app.errors import ApiError

ROLES = ("writer", "reader", "support")
API_KEY_BYTES = 32


@dataclass(frozen=True)
class AuthContext:
    firm_id: int
    role: str
    actor: str  # the API key's name, recorded in the audit log


def hash_api_key(raw_key: str) -> str:
    # Plain sha256 (no salt / slow hash) is fine here: keys are 256-bit random values, so they
    # cannot be brute-forced, and a deterministic hash lets us look a key up by index.
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def create_firm(conn: sqlite3.Connection, name: str) -> int:
    with write_transaction(conn):
        cursor = conn.execute(
            "INSERT INTO firms (name, created_at) VALUES (?, ?)", (name, utc_now_iso())
        )
    return cursor.lastrowid


def create_api_key(conn: sqlite3.Connection, firm_id: int, role: str, name: str) -> str:
    """Create a key and return the raw value. It is shown once; only its hash is stored."""
    if role not in ROLES:
        raise ValueError(f"unknown role: {role}")
    raw_key = secrets.token_urlsafe(API_KEY_BYTES)
    with write_transaction(conn):
        conn.execute(
            "INSERT INTO api_keys (firm_id, key_hash, role, name, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (firm_id, hash_api_key(raw_key), role, name, utc_now_iso()),
        )
    return raw_key


def get_auth(
    conn: Annotated[sqlite3.Connection, Depends(get_db)],
    x_api_key: Annotated[str | None, Header()] = None,
) -> AuthContext:
    if not x_api_key:
        raise ApiError(401, "unauthorized", "missing or invalid API key")
    row = conn.execute(
        "SELECT firm_id, role, name FROM api_keys WHERE key_hash = ?",
        (hash_api_key(x_api_key),),
    ).fetchone()
    if row is None:
        raise ApiError(401, "unauthorized", "missing or invalid API key")
    return AuthContext(firm_id=row["firm_id"], role=row["role"], actor=row["name"])


def require_role(*allowed_roles: str) -> Callable[[AuthContext], AuthContext]:
    """Build a dependency that lets through only the given roles (403 otherwise)."""
    unknown_roles = set(allowed_roles) - set(ROLES)
    if unknown_roles:
        raise ValueError(f"unknown roles: {sorted(unknown_roles)}")

    def check_role(auth: Annotated[AuthContext, Depends(get_auth)]) -> AuthContext:
        if auth.role not in allowed_roles:
            raise ApiError(403, "forbidden", f"role '{auth.role}' cannot perform this action")
        return auth

    return check_role
