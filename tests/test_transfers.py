import json

import pytest

from app.ledger import current_balance_minor


def _deposit(client, headers, client_ref, amount="100.00", currency="USD"):
    response = client.post(
        "/transactions",
        json={"client_ref": client_ref, "type": "deposit", "amount": amount,
              "currency": currency, "occurred_at": "2026-01-15"},
        headers=headers,
    )
    assert response.status_code == 201, response.json()
    return response.json()


def _transfer(client, headers, **overrides):
    body = {
        "from_client_ref": "ALICE",
        "to_client_ref": "BOB",
        "amount": "30.00",
        "currency": "USD",
        "occurred_at": "2026-02-01",
    }
    body.update(overrides)
    return client.post("/transfers", json=body, headers=headers)


def _balance(db, firm_id, client_ref, currency="USD"):
    client_id = db.execute(
        "SELECT id FROM clients WHERE firm_id = ? AND client_ref = ?", (firm_id, client_ref)
    ).fetchone()["id"]
    return current_balance_minor(db, firm_id, client_id, currency)


def _count(db, table):
    return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


@pytest.fixture
def alice_and_bob(client, headers_a_writer):
    _deposit(client, headers_a_writer, "ALICE", "100.00")
    _deposit(client, headers_a_writer, "BOB", "5.00")


def test_transfer_moves_money_and_keeps_the_total(
    client, db, firms, headers_a_writer, alice_and_bob
):
    firm_id = firms["a"]["firm_id"]

    response = _transfer(client, headers_a_writer, amount="30.00")

    assert response.status_code == 201
    body = response.json()
    out_leg, in_leg = body["transfer_out"], body["transfer_in"]
    assert (out_leg["type"], out_leg["client_ref"], out_leg["amount"]) == (
        "transfer_out", "ALICE", "-30.00",
    )
    assert (in_leg["type"], in_leg["client_ref"], in_leg["amount"]) == ("transfer_in", "BOB", "30.00")
    assert out_leg["transfer_id"] == in_leg["transfer_id"] == body["transfer_id"]
    assert _balance(db, firm_id, "ALICE") == 7000
    assert _balance(db, firm_id, "BOB") == 3500
    assert _balance(db, firm_id, "ALICE") + _balance(db, firm_id, "BOB") == 10500


def test_transfer_writes_one_audit_row(client, db, headers_a_writer, alice_and_bob):
    body = _transfer(client, headers_a_writer).json()

    audit = db.execute("SELECT * FROM audit_log WHERE action = 'transfer.create'").fetchall()

    assert len(audit) == 1
    assert audit[0]["entity_id"] == body["transfer_id"]
    assert audit[0]["actor"] == "firm-a-writer"
    details = json.loads(audit[0]["details_json"])
    assert (details["from_client_ref"], details["to_client_ref"]) == ("ALICE", "BOB")


def test_transfer_with_insufficient_funds_writes_nothing(
    client, db, firms, headers_a_writer, alice_and_bob
):
    transactions_before, audit_before = _count(db, "transactions"), _count(db, "audit_log")

    response = _transfer(client, headers_a_writer, amount="100.01")

    assert response.status_code == 422
    assert response.json()["error"] == "insufficient_funds"
    assert _count(db, "transactions") == transactions_before
    assert _count(db, "audit_log") == audit_before
    assert _balance(db, firms["a"]["firm_id"], "ALICE") == 10000


def test_transfer_in_a_currency_the_sender_does_not_hold_is_rejected(
    client, headers_a_writer, alice_and_bob
):
    response = _transfer(client, headers_a_writer, currency="EUR")

    assert response.json()["error"] == "insufficient_funds"


@pytest.mark.parametrize(
    ("overrides", "expected_errors"),
    [
        ({"to_client_ref": "ALICE"}, ["same_client"]),
        ({"amount": "-5"}, ["invalid_amount"]),
        ({"to_client_ref": "not valid!"}, ["invalid_client_ref:to_client_ref"]),
        ({"from_client_ref": None}, ["missing_field:from_client_ref"]),
        ({"currency": "XYZ"}, ["unknown_currency"]),
    ],
)
def test_invalid_transfer_is_rejected(
    client, db, headers_a_writer, alice_and_bob, overrides, expected_errors
):
    response = _transfer(client, headers_a_writer, **overrides)

    assert response.status_code == 422
    assert response.json() == {"error": "validation_failed", "detail": expected_errors}
    assert _count(db, "transactions") == 2


def test_transfer_to_unknown_client_is_404_and_creates_nothing(
    client, db, headers_a_writer, alice_and_bob
):
    response = _transfer(client, headers_a_writer, to_client_ref="BOBB")

    assert response.status_code == 404
    assert _count(db, "clients") == 2
    assert _count(db, "transactions") == 2


def test_transfer_to_another_firms_client_is_404(
    client, headers_a_writer, headers_b_writer, alice_and_bob
):
    _deposit(client, headers_b_writer, "CAROL")

    response = _transfer(client, headers_a_writer, to_client_ref="CAROL")

    assert response.status_code == 404


def test_transfer_with_used_external_id_is_409(client, db, headers_a_writer, alice_and_bob):
    first = _transfer(client, headers_a_writer, external_id="TR-1").json()

    second = _transfer(client, headers_a_writer, external_id="TR-1")

    assert second.status_code == 409
    assert second.json()["detail"]["transaction_id"] == first["transfer_out"]["id"]
    assert _count(db, "transactions") == 4


def test_a_transfer_leg_cannot_be_reversed_on_its_own(client, headers_a_writer, alice_and_bob):
    body = _transfer(client, headers_a_writer).json()

    response = client.post(
        f"/transactions/{body['transfer_in']['id']}/reverse",
        json={"reason": "wrong client"},
        headers=headers_a_writer,
    )

    assert response.status_code == 422
    assert response.json()["error"] == "cannot_reverse_transfer_leg"


@pytest.mark.parametrize("headers_fixture", ["headers_a_reader", "headers_a_support"])
def test_only_writers_can_transfer(client, request, headers_fixture, alice_and_bob):
    response = _transfer(client, request.getfixturevalue(headers_fixture))

    assert response.status_code == 403
