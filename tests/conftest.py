import pytest
from fastapi.testclient import TestClient

from app.auth import ROLES, create_api_key, create_firm
from app.db import get_connection, init_db
from app.main import app


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setenv("LEDGER_DB", path)
    init_db(path)
    return path


@pytest.fixture
def db(db_path):
    conn = get_connection(db_path)
    yield conn
    conn.close()


@pytest.fixture
def firms(db):
    """Two firms, A and B, each with one raw API key per role.

    Shape: {"a": {"firm_id": 1, "keys": {"writer": "...", ...}}, "b": {...}}
    """
    seeded = {}
    for label in ("a", "b"):
        firm_id = create_firm(db, f"Firm {label.upper()}")
        keys = {role: create_api_key(db, firm_id, role, f"firm-{label}-{role}") for role in ROLES}
        seeded[label] = {"firm_id": firm_id, "keys": keys}
    return seeded


@pytest.fixture
def client(db_path):
    with TestClient(app) as test_client:
        yield test_client


def _headers(raw_key):
    return {"X-API-Key": raw_key}


@pytest.fixture
def headers_a_writer(firms):
    return _headers(firms["a"]["keys"]["writer"])


@pytest.fixture
def headers_a_reader(firms):
    return _headers(firms["a"]["keys"]["reader"])


@pytest.fixture
def headers_a_support(firms):
    return _headers(firms["a"]["keys"]["support"])


@pytest.fixture
def headers_b_writer(firms):
    return _headers(firms["b"]["keys"]["writer"])


@pytest.fixture
def headers_b_reader(firms):
    return _headers(firms["b"]["keys"]["reader"])


@pytest.fixture
def headers_b_support(firms):
    return _headers(firms["b"]["keys"]["support"])
