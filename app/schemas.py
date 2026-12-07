"""Pydantic response models. Money is always a decimal string, never a float."""

import sqlite3
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.money import from_minor


class ImportRequest(BaseModel):
    # Rows stay as raw JSON values; ledger.validate_row checks each one so that a bad row is
    # reported per row instead of failing the whole request.
    model_config = ConfigDict(extra="forbid")

    rows: list[Any]


class TransactionOut(BaseModel):
    id: int
    client_ref: str
    type: str
    amount: str  # signed decimal string, e.g. "-10.50" for a withdrawal
    currency: str
    occurred_at: str
    recorded_at: str
    external_id: str | None
    reverses_id: int | None
    transfer_id: str | None
    reason: str | None
    possible_duplicate: bool
    created_by: str
    reversed_by: int | None  # id of the reversal, if this transaction has been reversed

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "TransactionOut":
        return cls(
            id=row["id"],
            client_ref=row["client_ref"],
            type=row["type"],
            amount=from_minor(row["amount_minor"], row["currency"]),
            currency=row["currency"],
            occurred_at=row["occurred_at"],
            recorded_at=row["recorded_at"],
            external_id=row["external_id"],
            reverses_id=row["reverses_id"],
            transfer_id=row["transfer_id"],
            reason=row["reason"],
            possible_duplicate=bool(row["possible_duplicate"]),
            created_by=row["created_by"],
            reversed_by=row["reversed_by"],
        )


class ReverseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = None  # required; ledger reports missing_field:reason if absent/blank


class ClientTransactionsOut(BaseModel):
    client_ref: str
    transactions: list[TransactionOut]
