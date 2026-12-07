import pytest


def _create(client, headers, **overrides):
    row = {
        "client_ref": "C-100",
        "type": "deposit",
        "amount": "100.00",
        "currency": "USD",
        "occurred_at": "2026-01-15",
    }
    row.update(overrides)
    response = client.post("/transactions", json=row, headers=headers)
    assert response.status_code == 201, response.json()
    return response.json()


def _reverse(client, headers, txn_id):
    response = client.post(
        f"/transactions/{txn_id}/reverse", json={"reason": "correction"}, headers=headers
    )
    assert response.status_code == 201, response.json()
    return response.json()


def _balance(client, headers, client_ref="C-100", **params):
    return client.get(f"/clients/{client_ref}/balance", params=params, headers=headers)


def _summary(client, headers, from_month, to_month, client_ref="C-100"):
    return client.get(
        f"/clients/{client_ref}/summary",
        params={"from": from_month, "to": to_month},
        headers=headers,
    )


# ---- balance ----


def test_as_of_excludes_later_transactions(client, headers_a_writer, headers_a_reader):
    _create(client, headers_a_writer, amount="100.00", occurred_at="2026-01-10")
    _create(client, headers_a_writer, amount="50.00", occurred_at="2026-04-02")

    quarter_end = _balance(client, headers_a_reader, as_of="2026-03-31")
    today = _balance(client, headers_a_reader)

    assert quarter_end.status_code == 200
    assert quarter_end.json() == {
        "client_ref": "C-100",
        "as_of": "2026-03-31",
        "known_at": None,
        "balances": [{"currency": "USD", "amount": "100.00"}],
    }
    assert today.json()["balances"] == [{"currency": "USD", "amount": "150.00"}]


def test_as_of_is_inclusive(client, headers_a_writer, headers_a_reader):
    _create(client, headers_a_writer, occurred_at="2026-03-31")

    response = _balance(client, headers_a_reader, as_of="2026-03-31")

    assert response.json()["balances"] == [{"currency": "USD", "amount": "100.00"}]


def test_currencies_are_separate_balances(client, headers_a_writer, headers_a_reader):
    _create(client, headers_a_writer, amount="100.00", currency="USD")
    _create(client, headers_a_writer, amount="80.00", currency="EUR")
    _create(client, headers_a_writer, amount="5000", currency="JPY")

    response = _balance(client, headers_a_reader)

    assert response.json()["balances"] == [
        {"currency": "EUR", "amount": "80.00"},
        {"currency": "JPY", "amount": "5000"},
        {"currency": "USD", "amount": "100.00"},
    ]


def test_known_at_reproduces_the_balance_before_a_correction(
    client, headers_a_writer, headers_a_reader
):
    deposit = _create(client, headers_a_writer, amount="100.00")
    reported_at = deposit["recorded_at"]  # what a report run at this moment would have seen
    _reverse(client, headers_a_writer, deposit["id"])

    as_reported = _balance(client, headers_a_reader, as_of="2026-01-31", known_at=reported_at)
    corrected = _balance(client, headers_a_reader, as_of="2026-01-31")

    assert as_reported.json()["balances"] == [{"currency": "USD", "amount": "100.00"}]
    assert corrected.json()["balances"] == [{"currency": "USD", "amount": "0.00"}]


def test_known_at_accepts_other_utc_offsets(client, headers_a_writer, headers_a_reader):
    _create(client, headers_a_writer)

    # Far in the past in any offset: nothing had been recorded yet.
    response = _balance(client, headers_a_reader, known_at="2020-01-01T05:30:00+05:30")

    assert response.status_code == 200
    assert response.json()["balances"] == []


def test_known_at_without_timezone_is_rejected(client, headers_a_writer, headers_a_reader):
    _create(client, headers_a_writer)

    response = _balance(client, headers_a_reader, known_at="2026-01-31T12:00:00")

    assert response.status_code == 422
    assert response.json() == {"error": "validation_failed", "detail": ["invalid_known_at"]}


def test_known_at_out_of_range_is_rejected_not_a_500(client, headers_a_writer, headers_a_reader):
    _create(client, headers_a_writer)

    # In UTC this moment is before year 1, which Python cannot represent.
    response = _balance(client, headers_a_reader, known_at="0001-01-01T00:00:00+01:00")

    assert response.status_code == 422
    assert response.json() == {"error": "validation_failed", "detail": ["invalid_known_at"]}


@pytest.mark.parametrize("as_of", ["2026-13-01", "yesterday", "31/03/2026"])
def test_bad_as_of_is_rejected(client, headers_a_writer, headers_a_reader, as_of):
    _create(client, headers_a_writer)

    response = _balance(client, headers_a_reader, as_of=as_of)

    assert response.status_code == 422
    assert response.json()["error"] == "invalid_request"


# ---- summary ----


def test_summary_matches_hand_calculated_values(client, headers_a_writer, headers_a_reader):
    # January: +1000.00 deposit, -200.00 withdrawal, -10.00 fee        -> net 790.00
    _create(client, headers_a_writer, amount="1000.00", occurred_at="2026-01-05")
    _create(client, headers_a_writer, type="withdrawal", amount="200.00", occurred_at="2026-01-12")
    _create(client, headers_a_writer, type="fee", amount="10.00", occurred_at="2026-01-31")
    # February: +500.00 deposit, -5.00 fee, fee reversed (+5.00)       -> net 500.00
    _create(client, headers_a_writer, amount="500.00", occurred_at="2026-02-01")
    february_fee = _create(client, headers_a_writer, type="fee", amount="5.00", occurred_at="2026-02-28")
    _reverse(client, headers_a_writer, february_fee["id"])
    # Outside the range / another currency: must not leak into the USD numbers.
    _create(client, headers_a_writer, amount="999.00", occurred_at="2026-03-01")
    _create(client, headers_a_writer, amount="42.00", currency="EUR", occurred_at="2026-01-20")

    response = _summary(client, headers_a_reader, "2026-01", "2026-02")

    assert response.status_code == 200
    assert response.json() == {
        "client_ref": "C-100",
        "from": "2026-01",
        "to": "2026-02",
        "months": [
            {"month": "2026-01", "currency": "EUR", "inflows": "42.00", "outflows": "0.00",
             "fees": "0.00", "reversals": "0.00", "net": "42.00"},
            {"month": "2026-01", "currency": "USD", "inflows": "1000.00", "outflows": "200.00",
             "fees": "10.00", "reversals": "0.00", "net": "790.00"},
            {"month": "2026-02", "currency": "USD", "inflows": "500.00", "outflows": "0.00",
             "fees": "5.00", "reversals": "5.00", "net": "500.00"},
        ],
    }


def test_summary_reversal_counts_in_the_original_month(client, headers_a_writer, headers_a_reader):
    deposit = _create(client, headers_a_writer, amount="100.00", occurred_at="2026-01-15")
    _reverse(client, headers_a_writer, deposit["id"])

    months = _summary(client, headers_a_reader, "2026-01", "2026-01").json()["months"]

    assert months == [
        {"month": "2026-01", "currency": "USD", "inflows": "100.00", "outflows": "0.00",
         "fees": "0.00", "reversals": "-100.00", "net": "0.00"},
    ]


def test_summary_range_crossing_a_year_end(client, headers_a_writer, headers_a_reader):
    _create(client, headers_a_writer, occurred_at="2025-12-31")
    _create(client, headers_a_writer, occurred_at="2026-01-01")

    months = _summary(client, headers_a_reader, "2025-12", "2025-12").json()["months"]

    assert [m["month"] for m in months] == ["2025-12"]
    assert months[0]["inflows"] == "100.00"


@pytest.mark.parametrize(
    ("from_month", "to_month", "code"),
    [
        ("2026-03", "2026-02", "invalid_range"),
        ("2023-01", "2026-01", "range_too_long"),  # 37 months
        ("2026-1", "2026-02", "invalid_month:from"),
        ("2026-01", "2026-13", "invalid_month:to"),
    ],
)
def test_summary_rejects_bad_ranges(
    client, headers_a_writer, headers_a_reader, from_month, to_month, code
):
    _create(client, headers_a_writer)

    response = _summary(client, headers_a_reader, from_month, to_month)

    assert response.status_code == 422
    assert response.json() == {"error": "validation_failed", "detail": [code]}


def test_summary_allows_exactly_36_months(client, headers_a_writer, headers_a_reader):
    _create(client, headers_a_writer)

    response = _summary(client, headers_a_reader, "2024-01", "2026-12")

    assert response.status_code == 200


def test_summary_requires_from_and_to(client, headers_a_writer, headers_a_reader):
    _create(client, headers_a_writer)

    response = client.get("/clients/C-100/summary", headers=headers_a_reader)

    assert response.status_code == 422
    assert response.json()["error"] == "invalid_request"


# ---- tenant isolation and roles ----


@pytest.mark.parametrize("path", ["balance", "summary?from=2026-01&to=2026-01"])
def test_other_firms_client_is_404(client, headers_a_writer, headers_b_reader, path):
    _create(client, headers_a_writer)

    response = client.get(f"/clients/C-100/{path}", headers=headers_b_reader)

    assert response.status_code == 404
    assert response.json() == {"error": "not_found", "detail": "client not found"}


def test_unknown_client_is_404(client, headers_a_reader):
    response = _balance(client, headers_a_reader, client_ref="NOBODY")

    assert response.status_code == 404


def test_same_client_ref_in_two_firms_sees_only_own_data(
    client, headers_a_writer, headers_b_writer, headers_a_reader, headers_b_reader
):
    _create(client, headers_a_writer, amount="100.00")
    _create(client, headers_b_writer, amount="7.00")

    balance_b = _balance(client, headers_b_reader).json()["balances"]
    summary_b = _summary(client, headers_b_reader, "2026-01", "2026-01").json()["months"]
    balance_a = _balance(client, headers_a_reader).json()["balances"]

    assert balance_b == [{"currency": "USD", "amount": "7.00"}]
    assert summary_b[0]["inflows"] == "7.00"
    assert balance_a == [{"currency": "USD", "amount": "100.00"}]


@pytest.mark.parametrize("path", ["balance", "summary?from=2026-01&to=2026-01"])
def test_support_role_cannot_read_balances(client, headers_a_writer, headers_a_support, path):
    _create(client, headers_a_writer)

    response = client.get(f"/clients/C-100/{path}", headers=headers_a_support)

    assert response.status_code == 403
