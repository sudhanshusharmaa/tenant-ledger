from datetime import datetime, timedelta, timezone

import pytest

from app.ledger import current_balance_minor


def _deposit(**overrides):
    row = {
        "client_ref": "C-100",
        "type": "deposit",
        "amount": "100.00",
        "currency": "USD",
        "occurred_at": "2026-01-15",
    }
    row.update(overrides)
    return row


def _balance_minor(db, firm_id, client_ref="C-100", currency="USD"):
    client = db.execute(
        "SELECT id FROM clients WHERE firm_id = ? AND client_ref = ?", (firm_id, client_ref)
    ).fetchone()
    return current_balance_minor(db, firm_id, client["id"], currency) if client else 0


def _audit_rows(db):
    return db.execute("SELECT * FROM audit_log ORDER BY id").fetchall()


def test_deposit_returns_201_with_amount_as_string(client, headers_a_writer):
    response = client.post("/transactions", json=_deposit(amount="10.50"), headers=headers_a_writer)

    assert response.status_code == 201
    body = response.json()
    assert body["amount"] == "10.50"
    assert body["type"] == "deposit"
    assert body["client_ref"] == "C-100"
    assert body["possible_duplicate"] is False
    assert body["created_by"] == "firm-a-writer"


def test_withdrawal_is_stored_as_negative_amount(client, headers_a_writer):
    client.post("/transactions", json=_deposit(), headers=headers_a_writer)

    response = client.post(
        "/transactions", json=_deposit(type="withdrawal", amount="40"), headers=headers_a_writer
    )

    assert response.status_code == 201
    assert response.json()["amount"] == "-40.00"


def test_small_deposits_sum_exactly(client, db, firms, headers_a_writer):
    client.post("/transactions", json=_deposit(amount="0.10"), headers=headers_a_writer)
    client.post("/transactions", json=_deposit(amount="0.20"), headers=headers_a_writer)

    assert _balance_minor(db, firms["a"]["firm_id"]) == 30


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        ({"amount": "-5.00"}, "invalid_amount"),
        ({"amount": "0"}, "invalid_amount"),
        ({"amount": 10.5}, "invalid_amount"),
        ({"currency": "XYZ"}, "unknown_currency"),
        ({"amount": "1.005"}, "too_many_decimals"),
        ({"currency": "JPY", "amount": "100.5"}, "too_many_decimals"),
        ({"type": "transfer_in"}, "invalid_type"),
        ({"client_ref": "bad ref!"}, "invalid_client_ref"),
        ({"client_ref": "C-100\n"}, "invalid_client_ref"),  # "$" alone would accept this
        ({"amount": "10.00\n"}, "invalid_amount"),
        ({"occurred_at": "2026-02-30"}, "invalid_date"),
        ({"external_id": "x" * 129}, "invalid_external_id"),
    ],
)
def test_invalid_row_is_rejected_with_code(client, headers_a_writer, overrides, expected_code):
    response = client.post("/transactions", json=_deposit(**overrides), headers=headers_a_writer)

    assert response.status_code == 422
    assert response.json() == {"error": "validation_failed", "detail": [expected_code]}


def test_future_date_is_rejected(client, headers_a_writer):
    tomorrow = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()

    response = client.post(
        "/transactions", json=_deposit(occurred_at=tomorrow), headers=headers_a_writer
    )

    assert response.status_code == 422
    assert response.json()["detail"] == ["future_date"]


def test_missing_fields_are_all_reported(client, headers_a_writer):
    row = _deposit()
    del row["currency"]
    row["amount"] = ""

    response = client.post("/transactions", json=row, headers=headers_a_writer)

    assert response.status_code == 422
    assert response.json()["detail"] == ["missing_field:amount", "missing_field:currency"]


def test_withdrawal_larger_than_balance_is_rejected_and_balance_unchanged(
    client, db, firms, headers_a_writer
):
    client.post("/transactions", json=_deposit(amount="50.00"), headers=headers_a_writer)

    response = client.post(
        "/transactions", json=_deposit(type="withdrawal", amount="50.01"), headers=headers_a_writer
    )

    assert response.status_code == 422
    assert response.json()["error"] == "insufficient_funds"
    assert _balance_minor(db, firms["a"]["firm_id"]) == 5000


def test_balance_in_another_currency_does_not_cover_a_fee(client, headers_a_writer):
    client.post("/transactions", json=_deposit(currency="EUR"), headers=headers_a_writer)

    response = client.post(
        "/transactions", json=_deposit(type="fee", amount="1.00"), headers=headers_a_writer
    )

    assert response.json()["error"] == "insufficient_funds"


def test_withdrawal_of_exact_balance_is_allowed(client, headers_a_writer):
    client.post("/transactions", json=_deposit(amount="50.00"), headers=headers_a_writer)

    response = client.post(
        "/transactions", json=_deposit(type="withdrawal", amount="50"), headers=headers_a_writer
    )

    assert response.status_code == 201


@pytest.mark.parametrize("headers_fixture", ["headers_a_reader", "headers_a_support"])
def test_non_writer_roles_get_403_on_post(client, request, headers_fixture):
    headers = request.getfixturevalue(headers_fixture)

    response = client.post("/transactions", json=_deposit(), headers=headers)

    assert response.status_code == 403
    assert response.json()["error"] == "forbidden"


def test_post_without_key_gets_401(client):
    response = client.post("/transactions", json=_deposit())

    assert response.status_code == 401


def test_duplicate_external_id_returns_409_and_inserts_nothing(client, db, headers_a_writer):
    first = client.post("/transactions", json=_deposit(external_id="EXT-1"), headers=headers_a_writer)

    second = client.post(
        "/transactions", json=_deposit(external_id="EXT-1"), headers=headers_a_writer
    )

    assert second.status_code == 409
    assert second.json() == {
        "error": "duplicate",
        "detail": {"external_id": "EXT-1", "transaction_id": first.json()["id"]},
    }
    assert db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


def test_same_external_id_in_another_firm_is_not_a_duplicate(
    client, headers_a_writer, headers_b_writer
):
    client.post("/transactions", json=_deposit(external_id="EXT-1"), headers=headers_a_writer)

    response = client.post(
        "/transactions", json=_deposit(external_id="EXT-1"), headers=headers_b_writer
    )

    assert response.status_code == 201


def test_same_row_without_external_id_is_flagged_as_possible_duplicate(client, headers_a_writer):
    client.post("/transactions", json=_deposit(), headers=headers_a_writer)

    response = client.post("/transactions", json=_deposit(), headers=headers_a_writer)

    assert response.status_code == 201
    assert response.json()["possible_duplicate"] is True


def test_firm_id_in_body_is_ignored(client, db, firms, headers_a_writer):
    response = client.post(
        "/transactions",
        json=_deposit(firm_id=firms["b"]["firm_id"]),
        headers=headers_a_writer,
    )

    stored = db.execute(
        "SELECT firm_id FROM transactions WHERE id = ?", (response.json()["id"],)
    ).fetchone()
    assert stored["firm_id"] == firms["a"]["firm_id"]


def test_same_client_ref_in_two_firms_are_separate_clients(
    client, db, firms, headers_a_writer, headers_b_writer
):
    client.post("/transactions", json=_deposit(amount="10.00"), headers=headers_a_writer)
    client.post("/transactions", json=_deposit(amount="99.00"), headers=headers_b_writer)

    assert _balance_minor(db, firms["a"]["firm_id"]) == 1000
    assert _balance_minor(db, firms["b"]["firm_id"]) == 9900


def test_each_successful_write_creates_one_audit_row_with_actor(client, db, headers_a_writer):
    first = client.post("/transactions", json=_deposit(), headers=headers_a_writer)
    second = client.post(
        "/transactions", json=_deposit(type="fee", amount="1.00"), headers=headers_a_writer
    )

    audit = _audit_rows(db)
    assert [row["entity_id"] for row in audit] == [
        str(first.json()["id"]),
        str(second.json()["id"]),
    ]
    assert {row["actor"] for row in audit} == {"firm-a-writer"}
    assert {row["action"] for row in audit} == {"transaction.create"}


def test_rejected_writes_create_no_audit_rows(client, db, headers_a_writer):
    client.post("/transactions", json=_deposit(amount="-1"), headers=headers_a_writer)
    client.post("/transactions", json=_deposit(type="withdrawal"), headers=headers_a_writer)

    assert _audit_rows(db) == []
    assert db.execute("SELECT COUNT(*) FROM clients").fetchone()[0] == 0


def test_non_object_body_uses_the_standard_error_shape(client, headers_a_writer):
    response = client.post("/transactions", json=[1, 2], headers=headers_a_writer)

    assert response.status_code == 422
    assert response.json()["error"] == "invalid_request"
