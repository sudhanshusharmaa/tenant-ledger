"""Pydantic response models. Money is always a decimal string, never a float."""

import json
import sqlite3
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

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


class CurrencyAmount(BaseModel):
    currency: str
    amount: str


class BalanceOut(BaseModel):
    client_ref: str
    as_of: str
    known_at: str | None
    balances: list[CurrencyAmount]


class MonthSummary(BaseModel):
    month: str  # YYYY-MM
    currency: str
    inflows: str  # deposits + transfers in
    outflows: str  # withdrawals + transfers out, as a positive number
    fees: str  # positive number
    reversals: str  # signed
    net: str  # signed: inflows - outflows - fees + reversals

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "MonthSummary":
        currency = row["currency"]
        return cls(
            month=row["month"],
            currency=currency,
            inflows=from_minor(row["inflows_minor"], currency),
            outflows=from_minor(row["outflows_minor"], currency),
            fees=from_minor(row["fees_minor"], currency),
            reversals=from_minor(row["reversals_minor"], currency),
            net=from_minor(row["net_minor"], currency),
        )


class SummaryOut(BaseModel):
    client_ref: str
    from_month: str = Field(serialization_alias="from")
    to_month: str = Field(serialization_alias="to")
    months: list[MonthSummary]


class TransferOut(BaseModel):
    transfer_id: str
    transfer_out: TransactionOut
    transfer_in: TransactionOut


class SupportViewOut(BaseModel):
    """Only what support needs to answer "is this account OK?". Adding a field here exposes it
    to the support role, so keep it minimal."""

    client_ref: str
    balances: list[CurrencyAmount]
    transaction_count: int
    last_activity_date: str | None


class AuditEntryOut(BaseModel):
    id: int
    actor: str
    action: str
    entity: str
    entity_id: str
    details: dict[str, Any]
    at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "AuditEntryOut":
        return cls(
            id=row["id"],
            actor=row["actor"],
            action=row["action"],
            entity=row["entity"],
            entity_id=row["entity_id"],
            details=json.loads(row["details_json"]),
            at=row["at"],
        )


class AuditLogOut(BaseModel):
    entries: list[AuditEntryOut]
