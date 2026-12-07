# AI notes draft (input for AI_USAGE.md)

## Step 1: scaffold
- Suggested `check_same_thread=False` on the sqlite3 connection: FastAPI can run a sync dependency
  and the handler on different threadpool threads; each connection is still used by one request.
- Added `pytest.ini` with `pythonpath = .` so `import app` works when running plain `pytest`.
- Added `tests/test_db.py` (not in the step spec) so the pragmas from CLAUDE.md are checked.
- `.gitignore` also covers `*.db-wal` / `*.db-shm` (WAL side files), `.idea/` and `.env`.
- Unsure: README mentions `scripts/seed.py`, which is not written until the auth/keys step.

## Step 2: schema, auth, tenant isolation
- Suggested DB-level guards beyond the spec (defence in depth for money correctness):
  - composite FK `(client_id, firm_id) -> clients(id, firm_id)`: a transaction can never point
    at another firm's client, even if app code has a bug.
  - CHECK that the sign of `amount_minor` matches the type; CHECK that reversals have
    `reverses_id` and `reason`.
- Added `app/errors.py` (`ApiError`), not in the layout: auth.py and later ledger.py both
  raise it and main.py renders it; putting it in main.py would create a circular import.
- Added `GET /me` (any valid key) so 401 and key->firm resolution can be tested over HTTP
  before any ledger endpoints exist. `require_role` is unit-tested directly for 403.
- Plain sha256 for API keys (not bcrypt): keys are 256-bit random, so brute force is not
  possible and a deterministic hash allows an indexed lookup.
- `import_batches.result_json` is nullable: the plan is to insert the batch row first to claim
  the idempotency key, then fill in the result.
- Added `ix_audit_log_firm_at` index (not in the spec) for the future audit query.
- Unsure / gap: creating firms and keys (seed/admin only) is not written to audit_log.
- `create_api_key` takes `conn` as its first argument (the spec listed only firm_id, role, name).
