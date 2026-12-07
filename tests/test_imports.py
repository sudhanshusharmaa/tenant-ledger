import json

import pytest

from app.ledger import MAX_IMPORT_ROWS, import_request_hash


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


def _post_import(client, headers, rows, key="import-1"):
    return client.post("/imports", json={"rows": rows}, headers={**headers, "Idempotency-Key": key})


def _count(db, table):
    return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


MIXED_FILE = [
    _row(external_id="E-1"),
    _row(amount="-5.00", external_id="E-2"),
    _row(external_id="E-3", amount="20.00"),
    _row(currency="XYZ", occurred_at="not-a-date"),
    _row(external_id="E-5", type="fee", amount="1.50"),
]


def test_valid_rows_are_accepted_and_invalid_rows_rejected(client, db, headers_a_writer):
    response = _post_import(client, headers_a_writer, MIXED_FILE)

    assert response.status_code == 200
    body = response.json()
    assert (body["accepted"], body["rejected"], body["duplicates"]) == (3, 2, 0)
    assert [row["status"] for row in body["rows"]] == [
        "accepted", "rejected", "accepted", "rejected", "accepted",
    ]
    assert body["rows"][1] == {"index": 1, "status": "rejected", "errors": ["invalid_amount"]}
    assert body["rows"][3]["errors"] == ["unknown_currency", "invalid_date"]
    assert _count(db, "transactions") == 3


def test_resending_same_file_with_same_key_returns_identical_result(client, db, headers_a_writer):
    first = _post_import(client, headers_a_writer, MIXED_FILE)

    second = _post_import(client, headers_a_writer, MIXED_FILE)

    assert second.status_code == 200
    assert second.json() == first.json()
    assert _count(db, "transactions") == 3
    assert _count(db, "import_batches") == 1


def test_same_key_with_different_body_returns_409(client, db, headers_a_writer):
    _post_import(client, headers_a_writer, MIXED_FILE)

    response = _post_import(client, headers_a_writer, [_row(external_id="OTHER")])

    assert response.status_code == 409
    assert response.json()["error"] == "idempotency_key_reused"
    assert _count(db, "transactions") == 3


def test_same_key_in_another_firm_is_independent(client, headers_a_writer, headers_b_writer):
    _post_import(client, headers_a_writer, MIXED_FILE)

    response = _post_import(client, headers_b_writer, [_row()])

    assert response.status_code == 200
    assert response.json()["accepted"] == 1


def test_row_with_existing_external_id_is_duplicate_and_not_inserted(
    client, db, headers_a_writer
):
    existing = client.post("/transactions", json=_row(external_id="E-1"), headers=headers_a_writer)

    response = _post_import(client, headers_a_writer, [_row(external_id="E-1")])

    assert response.json()["rows"] == [
        {"index": 0, "status": "duplicate", "transaction_id": existing.json()["id"]}
    ]
    assert response.json()["duplicates"] == 1
    assert _count(db, "transactions") == 1


def test_repeated_external_id_within_one_file_keeps_only_the_first(client, db, headers_a_writer):
    response = _post_import(
        client, headers_a_writer, [_row(external_id="E-1"), _row(external_id="E-1")]
    )

    rows = response.json()["rows"]
    assert rows[0]["status"] == "accepted"
    assert rows[1] == {"index": 1, "status": "duplicate", "transaction_id": rows[0]["transaction_id"]}
    assert _count(db, "transactions") == 1


def test_row_without_external_id_matching_existing_is_flagged(client, headers_a_writer):
    client.post("/transactions", json=_row(), headers=headers_a_writer)

    response = _post_import(client, headers_a_writer, [_row()])

    assert response.json()["rows"][0]["status"] == "accepted"
    assert response.json()["rows"][0]["possible_duplicate"] is True


def test_firm_b_can_import_an_external_id_used_by_firm_a(
    client, headers_a_writer, headers_b_writer
):
    _post_import(client, headers_a_writer, [_row(external_id="E-1")])

    response = _post_import(client, headers_b_writer, [_row(external_id="E-1")])

    assert response.json()["rows"][0]["status"] == "accepted"


def test_rows_are_applied_in_order_for_the_overdraft_check(client, headers_a_writer):
    rows = [
        _row(amount="10.00"),
        _row(type="withdrawal", amount="15.00"),
        _row(type="withdrawal", amount="5.00"),
    ]

    response = _post_import(client, headers_a_writer, rows)

    assert [row["status"] for row in response.json()["rows"]] == [
        "accepted", "rejected", "accepted",
    ]
    assert response.json()["rows"][1]["errors"] == ["insufficient_funds"]


@pytest.mark.parametrize("bad_row", [None, "a string", [1, 2], 42])
def test_non_object_row_is_rejected_without_failing_the_file(client, headers_a_writer, bad_row):
    response = _post_import(client, headers_a_writer, [bad_row, _row()])

    assert response.status_code == 200
    assert response.json()["rows"][0]["errors"] == ["invalid_row"]
    assert response.json()["rows"][1]["status"] == "accepted"


def test_import_writes_one_import_audit_row_and_one_per_transaction(
    client, db, headers_a_writer
):
    body = _post_import(client, headers_a_writer, MIXED_FILE).json()
    _post_import(client, headers_a_writer, MIXED_FILE)  # replay must not add audit rows

    audit = db.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
    import_rows = [row for row in audit if row["action"] == "import"]
    txn_rows = [row for row in audit if row["action"] == "transaction.create"]
    assert len(import_rows) == 1
    assert import_rows[0]["actor"] == "firm-a-writer"
    assert import_rows[0]["entity_id"] == str(body["batch_id"])
    details = json.loads(import_rows[0]["details_json"])
    assert (details["accepted"], details["rejected"], details["duplicates"]) == (3, 2, 0)
    assert len(txn_rows) == 3
    assert {json.loads(row["details_json"])["import_batch_id"] for row in txn_rows} == {
        body["batch_id"]
    }


def test_missing_idempotency_key_returns_400(client, db, headers_a_writer):
    response = client.post("/imports", json={"rows": [_row()]}, headers=headers_a_writer)

    assert response.status_code == 400
    assert response.json()["error"] == "missing_idempotency_key"
    assert _count(db, "transactions") == 0


def test_too_many_rows_returns_413_and_stores_nothing(client, db, headers_a_writer):
    rows = [_row(external_id=f"E-{i}") for i in range(MAX_IMPORT_ROWS + 1)]

    response = _post_import(client, headers_a_writer, rows)

    assert response.status_code == 413
    assert response.json()["error"] == "too_many_rows"
    assert _count(db, "transactions") == 0
    assert _count(db, "import_batches") == 0


def test_exactly_max_rows_is_allowed(client, db, headers_a_writer):
    rows = [_row(external_id=f"E-{i}", amount="1") for i in range(MAX_IMPORT_ROWS)]

    response = _post_import(client, headers_a_writer, rows)

    assert response.status_code == 200
    assert response.json()["accepted"] == MAX_IMPORT_ROWS


def test_reader_cannot_import(client, headers_a_reader):
    response = _post_import(client, headers_a_reader, [_row()])

    assert response.status_code == 403


def test_body_without_rows_list_returns_422(client, headers_a_writer):
    response = client.post(
        "/imports", json={"data": []}, headers={**headers_a_writer, "Idempotency-Key": "k"}
    )

    assert response.status_code == 422
    assert response.json()["error"] == "invalid_request"


def test_same_key_while_earlier_import_unfinished_returns_409(client, db, firms, headers_a_writer):
    # Simulate an import that claimed the key but never stored its result (e.g. a crash).
    db.execute(
        "INSERT INTO import_batches (firm_id, idempotency_key, request_hash, created_by,"
        " created_at) VALUES (?, 'import-1', ?, 'firm-a-writer', '2026-01-01T00:00:00+00:00')",
        (firms["a"]["firm_id"], import_request_hash([_row()])),
    )

    response = _post_import(client, headers_a_writer, [_row()])

    assert response.status_code == 409
    assert response.json()["error"] == "import_in_progress"
    assert _count(db, "transactions") == 0
