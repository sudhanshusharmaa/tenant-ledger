import sqlite3

import pytest
from fastapi.testclient import TestClient

import app.main
from app.main import app as fastapi_app


@pytest.fixture
def client_without_reraise(db_path):
    # The default TestClient re-raises server errors; here we want to see the HTTP response.
    with TestClient(fastapi_app, raise_server_exceptions=False) as test_client:
        yield test_client


def _failing_list(error):
    def fail(*args, **kwargs):
        raise error

    return fail


def test_unexpected_error_keeps_error_shape_and_hides_details(
    client_without_reraise, headers_a_reader, monkeypatch
):
    monkeypatch.setattr(
        app.main, "list_client_transactions", _failing_list(RuntimeError("secret internals"))
    )

    response = client_without_reraise.get("/clients/C-1/transactions", headers=headers_a_reader)

    assert response.status_code == 500
    assert response.json() == {"error": "internal_error", "detail": "unexpected error"}
    assert "secret internals" not in response.text


def test_locked_database_returns_503_so_clients_can_retry(
    client_without_reraise, headers_a_reader, monkeypatch
):
    monkeypatch.setattr(
        app.main,
        "list_client_transactions",
        _failing_list(sqlite3.OperationalError("database is locked")),
    )

    response = client_without_reraise.get("/clients/C-1/transactions", headers=headers_a_reader)

    assert response.status_code == 503
    assert response.json()["error"] == "database_busy"
