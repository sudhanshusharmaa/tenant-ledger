import pytest


def _deposit(client, headers, client_ref="C-100", amount="100.00"):
    response = client.post(
        "/transactions",
        json={"client_ref": client_ref, "type": "deposit", "amount": amount,
              "currency": "USD", "occurred_at": "2026-01-15"},
        headers=headers,
    )
    assert response.status_code == 201, response.json()
    return response.json()


def test_audit_shows_who_changed_what_and_when_newest_first(
    client, headers_a_writer, headers_a_reader
):
    deposit = _deposit(client, headers_a_writer)
    reversal = client.post(
        f"/transactions/{deposit['id']}/reverse", json={"reason": "typo"}, headers=headers_a_writer
    ).json()

    response = client.get("/audit", headers=headers_a_reader)

    assert response.status_code == 200
    entries = response.json()["entries"]
    assert [(e["action"], e["entity_id"]) for e in entries] == [
        ("transaction.reverse", str(reversal["id"])),
        ("transaction.create", str(deposit["id"])),
    ]
    assert {e["actor"] for e in entries} == {"firm-a-writer"}
    assert entries[0]["details"]["reason"] == "typo"
    assert entries[0]["details"]["reverses_id"] == deposit["id"]
    assert entries[0]["at"] >= entries[1]["at"]


def test_audit_can_be_filtered_by_entity_and_id(client, headers_a_writer, headers_a_reader):
    first = _deposit(client, headers_a_writer)
    _deposit(client, headers_a_writer, client_ref="C-200")

    response = client.get(
        "/audit",
        params={"entity": "transaction", "entity_id": str(first["id"])},
        headers=headers_a_reader,
    )

    entries = response.json()["entries"]
    assert len(entries) == 1
    assert entries[0]["details"]["client_ref"] == "C-100"


def test_audit_only_shows_the_callers_firm(
    client, headers_a_writer, headers_b_writer, headers_b_reader
):
    _deposit(client, headers_a_writer, client_ref="ONLY-A")
    _deposit(client, headers_b_writer, client_ref="ONLY-B")

    entries = client.get("/audit", headers=headers_b_reader).json()["entries"]

    assert [e["details"]["client_ref"] for e in entries] == ["ONLY-B"]


def test_audit_limit(client, headers_a_writer, headers_a_reader):
    for _ in range(3):
        _deposit(client, headers_a_writer)

    response = client.get("/audit", params={"limit": 2}, headers=headers_a_reader)

    assert len(response.json()["entries"]) == 2


@pytest.mark.parametrize(
    ("params", "expected_error"),
    [
        ({"entity": "firm"}, "validation_failed"),
        ({"limit": 0}, "invalid_request"),
        ({"limit": 501}, "invalid_request"),
    ],
)
def test_audit_rejects_bad_filters(client, headers_a_reader, params, expected_error):
    response = client.get("/audit", params=params, headers=headers_a_reader)

    assert response.status_code == 422
    assert response.json()["error"] == expected_error
