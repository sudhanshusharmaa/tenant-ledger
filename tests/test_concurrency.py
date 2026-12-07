from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

WITHDRAWAL_COUNT = 10


def _withdraw(client, headers):
    return client.post(
        "/transactions",
        json={"client_ref": "C-100", "type": "withdrawal", "amount": "20.00",
              "currency": "USD", "occurred_at": "2026-01-15"},
        headers=headers,
    )


def test_concurrent_withdrawals_never_overdraw(client, headers_a_writer, headers_a_reader):
    client.post(
        "/transactions",
        json={"client_ref": "C-100", "type": "deposit", "amount": "100.00",
              "currency": "USD", "occurred_at": "2026-01-15"},
        headers=headers_a_writer,
    )

    # Each request runs in the server's threadpool with its own DB connection. Without
    # BEGIN IMMEDIATE, two requests could both read balance 20.00 and both withdraw it.
    with ThreadPoolExecutor(max_workers=WITHDRAWAL_COUNT) as pool:
        responses = list(
            pool.map(lambda _: _withdraw(client, headers_a_writer), range(WITHDRAWAL_COUNT))
        )

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [201] * 5 + [422] * 5
    assert {r.json()["error"] for r in responses if r.status_code == 422} == {"insufficient_funds"}
    balance = client.get("/clients/C-100/balance", headers=headers_a_reader).json()
    assert balance["balances"] == [{"currency": "USD", "amount": "0.00"}]


def test_concurrent_transfers_never_overdraw(client, headers_a_writer, headers_a_reader):
    for client_ref, amount in (("ALICE", "100.00"), ("BOB", "100.00")):
        client.post(
            "/transactions",
            json={"client_ref": client_ref, "type": "deposit", "amount": amount,
                  "currency": "USD", "occurred_at": "2026-01-15"},
            headers=headers_a_writer,
        )

    def transfer(index):
        # Alternate directions so both clients are debited concurrently.
        source, target = ("ALICE", "BOB") if index % 2 == 0 else ("BOB", "ALICE")
        return client.post(
            "/transfers",
            json={"from_client_ref": source, "to_client_ref": target, "amount": "30.00",
                  "currency": "USD", "occurred_at": "2026-01-15"},
            headers=headers_a_writer,
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        responses = list(pool.map(transfer, range(20)))

    assert {r.status_code for r in responses} <= {201, 422}
    total = Decimal(0)
    for client_ref in ("ALICE", "BOB"):
        balances = client.get(f"/clients/{client_ref}/balance", headers=headers_a_reader).json()
        amount = Decimal(balances["balances"][0]["amount"])
        assert amount >= 0
        total += amount
    assert total == Decimal("200.00")  # money is neither created nor destroyed
