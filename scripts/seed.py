"""Create two demo firms with a writer, reader and support key each, and print the raw keys.

Run: python -m scripts.seed   (uses LEDGER_DB, default ledger.db)
"""

import sys

from app.auth import ROLES, create_api_key, create_firm
from app.db import get_connection, get_db_path, init_db

DEMO_FIRMS = ("Northbridge Advisory", "Harbor Wealth")


def main() -> int:
    db_path = get_db_path()
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        placeholders = ", ".join("?" for _ in DEMO_FIRMS)
        existing = conn.execute(
            f"SELECT name FROM firms WHERE name IN ({placeholders})", DEMO_FIRMS
        ).fetchall()
        if existing:
            print(f"{db_path} is already seeded; raw keys cannot be shown again.", file=sys.stderr)
            print("Delete the database file to re-seed.", file=sys.stderr)
            return 1

        for firm_name in DEMO_FIRMS:
            firm_id = create_firm(conn, firm_name)
            print(f"{firm_name} (firm_id={firm_id})")
            for role in ROLES:
                raw_key = create_api_key(conn, firm_id, role, name=f"{firm_name} {role}")
                print(f"  {role:<8} X-API-Key: {raw_key}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
