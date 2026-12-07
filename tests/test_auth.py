import pytest

from app.auth import AuthContext, hash_api_key, require_role
from app.errors import ApiError


def test_missing_api_key_returns_401(client):
    response = client.get("/me")

    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized", "detail": "missing or invalid API key"}


def test_unknown_api_key_returns_401(client, firms):
    response = client.get("/me", headers={"X-API-Key": "not-a-real-key"})

    assert response.status_code == 401
    assert response.json()["error"] == "unauthorized"


def test_valid_key_resolves_to_its_own_firm_and_role(client, firms, headers_a_reader):
    response = client.get("/me", headers=headers_a_reader)

    assert response.status_code == 200
    assert response.json() == {
        "firm_id": firms["a"]["firm_id"],
        "role": "reader",
        "actor": "firm-a-reader",
    }


def test_firm_b_key_resolves_to_firm_b(client, firms, headers_b_writer):
    response = client.get("/me", headers=headers_b_writer)

    assert response.json()["firm_id"] == firms["b"]["firm_id"]


def test_only_the_key_hash_is_stored(db, firms):
    raw_key = firms["a"]["keys"]["writer"]

    stored_hashes = [row["key_hash"] for row in db.execute("SELECT key_hash FROM api_keys")]

    assert hash_api_key(raw_key) in stored_hashes
    assert raw_key not in stored_hashes


def test_require_role_allows_listed_role():
    check_role = require_role("writer", "reader")
    auth = AuthContext(firm_id=1, role="reader", actor="r")

    assert check_role(auth) is auth


def test_require_role_rejects_other_roles_with_403():
    check_role = require_role("writer")

    with pytest.raises(ApiError) as excinfo:
        check_role(AuthContext(firm_id=1, role="support", actor="s"))

    assert excinfo.value.status_code == 403
    assert excinfo.value.error == "forbidden"


def test_require_role_rejects_unknown_role_names():
    with pytest.raises(ValueError):
        require_role("admin")
