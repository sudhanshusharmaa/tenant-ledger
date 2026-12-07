import json

import pytest

from app import ledger
from app.ledger import current_balance_minor


def _row(**overrides):
    row = {
        "client_ref": "C-100",
        "type": "deposit",
        "amount": "100.00",
        "currency": "USD",
        "occurred_at": "2026-01-15",
    }
    row.update(overrides)
    return row


def _create(client, headers, **overrides):
    response = client.post("/transactions", json=_row(**overrides), headers=headers)
    assert response.status_code == 201, response.json()
    return response.json()


def _reverse(client, headers, txn_id, reason="entered twice by mistake"):
    return client.post(f"/transactions/{txn_id}/reverse", json={"reason": reason}, headers=headers)


def _balance(db, firm_id, client_ref="C-100", currency="USD"):
    client_id = db.execute(
        "SELECT id FROM clients WHERE firm_id = ? AND client_ref = ?", (firm_id, client_ref)
    ).fetchone()["id"]
    return current_balance_minor(db, firm_id, client_id, currency)


def _stored_row(db, txn_id):
    return dict(db.execute("SELECT * FROM transactions WHERE id = ?", (txn_id,)).fetchone())


def test_reversal_nets_balance_to_zero_and_keeps_the_original(
    client, db, firms, headers_a_writer
):
    original = _create(client, headers_a_writer)
    original_before = _stored_row(db, original["id"])

    response = _reverse(client, headers_a_writer, original["id"])

    assert response.status_code == 201
    reversal = response.json()
    assert reversal["type"] == "reversal"
    assert reversal["amount"] == "-100.00"
    assert reversal["reverses_id"] == original["id"]
    assert reversal["reason"] == "entered twice by mistake"
    assert reversal["occurred_at"] == original["occurred_at"]
    assert reversal["recorded_at"] > original["recorded_at"]
    assert _balance(db, firms["a"]["firm_id"]) == 0
    assert _stored_row(db, original["id"]) == original_before


def test_reversing_a_withdrawal_gives_the_money_back(client, db, firms, headers_a_writer):
    _create(client, headers_a_writer)
    withdrawal = _create(client, headers_a_writer, type="withdrawal", amount="100.00")

    response = _reverse(client, headers_a_writer, withdrawal["id"])

    assert response.json()["amount"] == "100.00"
    assert _balance(db, firms["a"]["firm_id"]) == 10000


def test_second_reversal_returns_409(client, db, headers_a_writer):
    original = _create(client, headers_a_writer)
    first = _reverse(client, headers_a_writer, original["id"])

    second = _reverse(client, headers_a_writer, original["id"])

    assert second.status_code == 409
    assert second.json() == {"error": "already_reversed", "detail": {"reversed_by": first.json()["id"]}}
    assert db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2


def test_unique_constraint_is_the_final_guard_against_double_reversal(
    client, headers_a_writer, monkeypatch
):
    # A withdrawal: reversing it adds money, so the overdraft check cannot stop it first.
    _create(client, headers_a_writer)
    withdrawal = _create(client, headers_a_writer, type="withdrawal", amount="10.00")
    _reverse(client, headers_a_writer, withdrawal["id"])
    # Pretend the pre-check missed the earlier reversal: the DB constraint must still refuse.
    monkeypatch.setattr(ledger, "_find_reversal_of", lambda *args: None)

    response = _reverse(client, headers_a_writer, withdrawal["id"])

    assert response.status_code == 409
    assert response.json()["error"] == "already_reversed"


def test_reversing_a_reversal_returns_422(client, headers_a_writer):
    original = _create(client, headers_a_writer)
    reversal = _reverse(client, headers_a_writer, original["id"]).json()

    response = _reverse(client, headers_a_writer, reversal["id"])

    assert response.status_code == 422
    assert response.json()["error"] == "cannot_reverse_reversal"


def test_other_firms_transaction_looks_exactly_like_a_missing_one(
    client, db, headers_a_writer, headers_b_writer
):
    firm_a_txn = _create(client, headers_a_writer)

    other_firm = _reverse(client, headers_b_writer, firm_a_txn["id"])
    missing = _reverse(client, headers_b_writer, 999_999)

    assert other_firm.status_code == 404
    assert other_firm.json() == missing.json() == {
        "error": "not_found",
        "detail": "transaction not found",
    }
    assert db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


@pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": "   "}, {"reason": None}])
def test_reversal_without_reason_returns_422(client, db, headers_a_writer, body):
    original = _create(client, headers_a_writer)

    response = client.post(
        f"/transactions/{original['id']}/reverse", json=body, headers=headers_a_writer
    )

    assert response.status_code == 422
    assert response.json() == {"error": "validation_failed", "detail": ["missing_field:reason"]}
    assert db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


def test_reversing_a_deposit_already_withdrawn_is_insufficient_funds(
    client, db, firms, headers_a_writer
):
    deposit = _create(client, headers_a_writer)
    _create(client, headers_a_writer, type="withdrawal", amount="60.00")

    response = _reverse(client, headers_a_writer, deposit["id"])

    assert response.status_code == 422
    assert response.json()["error"] == "insufficient_funds"
    assert _balance(db, firms["a"]["firm_id"]) == 4000


@pytest.mark.parametrize("txn_id", ["abc", "0", str(2**63)])
def test_invalid_transaction_id_returns_422(client, headers_a_writer, txn_id):
    response = _reverse(client, headers_a_writer, txn_id)

    assert response.status_code == 422
    assert response.json()["error"] == "invalid_request"


@pytest.mark.parametrize("headers_fixture", ["headers_a_reader", "headers_a_support"])
def test_only_writers_can_reverse(client, request, headers_a_writer, headers_fixture):
    original = _create(client, headers_a_writer)

    response = _reverse(client, request.getfixturevalue(headers_fixture), original["id"])

    assert response.status_code == 403


def test_reversal_writes_audit_row_with_reason(client, db, headers_a_writer):
    original = _create(client, headers_a_writer)
    reversal = _reverse(client, headers_a_writer, original["id"], reason="wrong amount").json()

    audit = db.execute(
        "SELECT * FROM audit_log WHERE action = 'transaction.reverse'"
    ).fetchall()

    assert len(audit) == 1
    assert audit[0]["actor"] == "firm-a-writer"
    assert audit[0]["entity_id"] == str(reversal["id"])
    details = json.loads(audit[0]["details_json"])
    assert details["reason"] == "wrong amount"
    assert details["reverses_id"] == original["id"]


def test_client_transactions_are_ordered_and_show_reversal_links(
    client, headers_a_writer, headers_a_reader
):
    later = _create(client, headers_a_writer, occurred_at="2026-02-01")
    earlier = _create(client, headers_a_writer, occurred_at="2026-01-01", external_id="E-1")
    reversal = _reverse(client, headers_a_writer, later["id"]).json()

    response = client.get("/clients/C-100/transactions", headers=headers_a_reader)

    assert response.status_code == 200
    body = response.json()
    assert body["client_ref"] == "C-100"
    listed = {txn["id"]: txn for txn in body["transactions"]}
    assert [txn["id"] for txn in body["transactions"]] == [earlier["id"], later["id"], reversal["id"]]
    assert listed[later["id"]]["reversed_by"] == reversal["id"]
    assert listed[reversal["id"]]["reverses_id"] == later["id"]
    assert listed[reversal["id"]]["reason"] == "entered twice by mistake"
    assert listed[earlier["id"]]["reversed_by"] is None
    assert listed[earlier["id"]]["possible_duplicate"] is False


def test_client_transactions_only_show_the_callers_firm(
    client, headers_a_writer, headers_b_writer, headers_b_reader
):
    _create(client, headers_a_writer, amount="10.00")
    _create(client, headers_b_writer, amount="99.00")

    response = client.get("/clients/C-100/transactions", headers=headers_b_reader)

    assert [txn["amount"] for txn in response.json()["transactions"]] == ["99.00"]


def test_other_firms_client_returns_404(client, headers_a_writer, headers_b_reader):
    _create(client, headers_a_writer, client_ref="ONLY-A")

    response = client.get("/clients/ONLY-A/transactions", headers=headers_b_reader)

    assert response.status_code == 404
    assert response.json() == {"error": "not_found", "detail": "client not found"}


def test_support_role_cannot_list_transactions(client, headers_a_writer, headers_a_support):
    _create(client, headers_a_writer)

    response = client.get("/clients/C-100/transactions", headers=headers_a_support)

    assert response.status_code == 403
