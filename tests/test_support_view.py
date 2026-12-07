import pytest


def _create(client, headers, **overrides):
    row = {
        "client_ref": "C-100",
        "type": "deposit",
        "amount": "100.00",
        "currency": "USD",
        "occurred_at": "2026-01-15",
        "external_id": "SECRET-EXT-1",
    }
    row.update(overrides)
    response = client.post("/transactions", json=row, headers=headers)
    assert response.status_code == 201, response.json()
    return response.json()


@pytest.fixture
def account(client, headers_a_writer):
    _create(client, headers_a_writer, amount="123.45")
    _create(client, headers_a_writer, type="fee", amount="3.45", occurred_at="2026-03-02",
            external_id="SECRET-EXT-2")
    _create(client, headers_a_writer, amount="50.00", currency="EUR", external_id="SECRET-EXT-3")


def test_support_view_shows_only_the_minimal_fields(client, headers_a_support, account):
    response = client.get("/clients/C-100/support-view", headers=headers_a_support)

    assert response.status_code == 200
    assert response.json() == {
        "client_ref": "C-100",
        "balances": [
            {"currency": "EUR", "amount": "50.00"},
            {"currency": "USD", "amount": "120.00"},
        ],
        "transaction_count": 3,
        "last_activity_date": "2026-03-02",
    }
    text = response.text
    assert "SECRET-EXT" not in text
    assert "123.45" not in text and "3.45" not in text  # no individual amounts


@pytest.mark.parametrize("headers_fixture", ["headers_a_reader", "headers_a_writer"])
def test_reader_and_writer_can_use_support_view(client, request, account, headers_fixture):
    response = client.get(
        "/clients/C-100/support-view", headers=request.getfixturevalue(headers_fixture)
    )

    assert response.status_code == 200


def test_support_view_of_another_firms_client_is_404(client, headers_b_support, account):
    response = client.get("/clients/C-100/support-view", headers=headers_b_support)

    assert response.status_code == 404


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/clients/C-100/transactions", None),
        ("GET", "/clients/C-100/balance", None),
        ("GET", "/clients/C-100/balance?as_of=2026-01-31", None),
        ("GET", "/clients/C-100/summary?from=2026-01&to=2026-03", None),
        ("GET", "/audit", None),
        ("POST", "/transactions", {"client_ref": "C-100", "type": "deposit", "amount": "1",
                                   "currency": "USD", "occurred_at": "2026-01-15"}),
        ("POST", "/imports", {"rows": []}),
        ("POST", "/transactions/1/reverse", {"reason": "x"}),
        ("POST", "/transfers", {"from_client_ref": "C-100", "to_client_ref": "C-200",
                                "amount": "1", "currency": "USD", "occurred_at": "2026-01-15"}),
    ],
)
def test_support_gets_403_everywhere_else(client, headers_a_support, account, method, path, body):
    headers = {**headers_a_support, "Idempotency-Key": "k-1"}

    response = client.request(method, path, json=body, headers=headers)

    assert response.status_code == 403
    assert response.json()["error"] == "forbidden"
