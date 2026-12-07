from app.db import get_connection


def test_connection_applies_required_pragmas(tmp_path):
    conn = get_connection(str(tmp_path / "pragmas.db"))
    try:
        assert conn.isolation_level is None
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()
