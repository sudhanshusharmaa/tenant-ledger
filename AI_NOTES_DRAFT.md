# AI notes draft (input for AI_USAGE.md)

## Step 1: scaffold
- Suggested `check_same_thread=False` on the sqlite3 connection: FastAPI can run a sync dependency
  and the handler on different threadpool threads; each connection is still used by one request.
- Added `pytest.ini` with `pythonpath = .` so `import app` works when running plain `pytest`.
- Added `tests/test_db.py` (not in the step spec) so the pragmas from CLAUDE.md are checked.
- `.gitignore` also covers `*.db-wal` / `*.db-shm` (WAL side files), `.idea/` and `.env`.
- Unsure: README mentions `scripts/seed.py`, which is not written until the auth/keys step.
