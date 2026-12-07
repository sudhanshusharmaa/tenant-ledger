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

## Step 3: single transaction recording
- Suggested refusing JSON floats for `amount` (must be a decimal string like "10.50" or an
  integer): Python's json parser turns 10.5 into a binary float before our code sees it.
  `parse_amount` also uses a strict regex, because `Decimal()` alone accepts "1_000", "1e3",
  " 5", "NaN".
- `to_minor` compares the amount with its value rounded to the currency's decimals instead of
  counting digits, so "10.500" USD is accepted (same value as 10.50), "10.501" is not.
- Added `MAX_AMOUNT_MINOR = 10**15` (not in the spec) so a single huge amount cannot overflow
  SQLite's 64-bit INTEGER (Python would raise OverflowError -> 500).
- `validate_row` returns `(parsed_row, errors)` instead of only errors, so values are parsed
  once and record_transaction / imports reuse them.
- Extra error codes not in the spec: `invalid_date` (unparseable / impossible date like
  2026-02-30), `invalid_external_id` (not a string, empty, or >128 chars), `invalid_row`
  (row is not a JSON object, for imports).
- Body is a plain dict validated by `validate_row` (not a pydantic model) so POST /transactions
  and bulk imports report the same error codes.
- Validation runs BEFORE `BEGIN IMMEDIATE` to keep the write lock short; hard-duplicate check
  is first inside the transaction. A rejected write rolls back, so no stray client row is left.
- Response `amount` is SIGNED ("-40.00" for a withdrawal) to match the ledger.
- Error handlers for RequestValidationError and framework 404/405 so every error uses
  `{"error", "detail"}`.
- Unsure: for an unknown currency we cannot check decimals, so only unknown_currency (plus
  invalid_amount if the format is wrong) is reported. "Future date" uses the UTC date, so a
  client in UTC+ late at night could see their "today" rejected. Extra body fields are ignored.
- Caught my own bug before tests: `currency in dict` raised TypeError for a non-string currency
  (e.g. a list); added `_is_known_currency`.
