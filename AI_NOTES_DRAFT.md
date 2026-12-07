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

## Step 4: bulk import
- Idempotency key is CLAIMED first (insert import_batches row with result_json NULL inside
  BEGIN IMMEDIATE), rows are processed, then result_json + the "import" audit row are written
  in one transaction. Two concurrent requests with the same key cannot both process the file:
  the second sees an unfinished batch and gets 409 `import_in_progress` (code not in the spec).
- Trade-off I flagged: because each row commits on its own (as specified), a crash mid-import
  leaves the batch unfinished and that key stays 409 forever; the client must retry with a new
  key (rows with external_id are then deduped; rows without one would only be flagged
  possible_duplicate). Alternative: one BEGIN IMMEDIATE for the whole file with a SAVEPOINT
  per row: bad rows still do not block good ones, and a crash leaves nothing behind.
- New imports also return 200 (not 201), so a replay is byte-identical, status included.
- Duplicate rows report `transaction_id` = the EXISTING transaction holding that external_id.
- Each row's `transaction.create` audit entry carries `import_batch_id`, so compliance can trace
  a transaction back to the file it came from.
- Extra: 400 `invalid_idempotency_key` for keys over 255 chars; `extra="forbid"` on the body;
  non-object rows are rejected per row with `invalid_row`.
- Not handled: the request body size itself is not capped before parsing (only row count).

## Step 5: reversals
- Check order inside one BEGIN IMMEDIATE: not found (404) -> is a reversal (422) -> already
  reversed (409) -> overdraft (422) -> insert. So a second reversal of a deposit gives a clear
  409, not a confusing insufficient_funds.
- UNIQUE(reverses_id) is the final guard: an IntegrityError on that column is mapped to 409;
  any other IntegrityError is re-raised. Tested by monkeypatching the pre-check away.
  (My first version of that test failed: I reversed a deposit, so the overdraft check fired
  first. Fixed the test by reversing a withdrawal instead.)
- 404 body is identical for "does not exist" and "belongs to another firm" (tested).
- Path id limited to 1..2^63-1: larger ints make the sqlite3 driver raise OverflowError (500).
- `reversed_by` comes from a LEFT JOIN on reverses_id (which has a unique index), shared by all
  transaction reads via TRANSACTION_SELECT; it is on every TransactionOut, not only the list.
- Reason: required, stripped, max 500 chars (`missing_field:reason` / `invalid_reason`).
- Not done / unsure: GET /clients/{ref}/transactions has no pagination yet. Reversing one leg
  of a transfer is not blocked yet; the transfers step must decide (reverse both legs together).

## Step 6: balances and summaries
- Changed `utc_now_iso()` to always write 6 microsecond digits (`isoformat(timespec=
  "microseconds")`): plain `isoformat()` omits them when they are 0, and `known_at` is compared
  to `recorded_at` as TEXT in SQL, so every stored timestamp must have the same fixed width.
  `known_at` is converted to UTC in that same format before comparing.
- `known_at` without a timezone is rejected (422 `invalid_known_at`) instead of guessing UTC.
- Optional `known_at` filter uses one static query `(? IS NULL OR recorded_at <= ?)` rather
  than building SQL strings.
- Summary filters on an occurred_at DATE RANGE, not `strftime(...)` in WHERE, so the
  (firm_id, client_id, currency, occurred_at) index is used (checked with EXPLAIN QUERY PLAN:
  index search on firm_id+client_id, temp b-tree only for the GROUP BY).
- Reversals keep the original's occurred_at, so they land in the corrected month; summary
  shows `reversals` separately AND inside `net` (net = inflows - outflows - fees + reversals).
- A currency whose balance nets to zero is still listed ("0.00"); currencies with no rows up to
  as_of are omitted. Months with no activity are omitted from the summary.
- New codes: `invalid_month:from|to`, `invalid_range`, `range_too_long`, `invalid_known_at`.
- Not done: summary is per client and computed on read. A firm-wide dashboard would need a
  monthly rollup table updated inside the same write transaction.

## Step 7: transfers, support view, concurrency
- Transfer: one write_transaction for both legs + one audit row (action `transfer.create`,
  entity_id = transfer_id uuid). external_id is UNIQUE per firm, so it is stored on the
  transfer_out leg only; a re-sent transfer with the same external_id -> 409.
- Decision: both clients must ALREADY exist (404 otherwise, same body as another firm's
  client). A typo in to_client_ref must not silently create a new client and park money there.
- Decision: reversing a single transfer leg is now blocked (422 `cannot_reverse_transfer_leg`);
  correct a wrong transfer by posting the opposite transfer. Alternative (not built): reverse
  both legs atomically.
- Refactored `validate_row` so transfers reuse the currency/amount/date/external_id checks
  (`_validate_money_fields`). New codes: `same_client`, `invalid_client_ref:<field>`.
- Role decision: support may call only `/me` and `/clients/{ref}/support-view`. Everything
  else (transaction list, balance incl. history, summary, all writes) is 403 for support
  (one parametrized test covers all 8 endpoints). Support view shows current balances per
  currency, transaction_count and last_activity_date (max occurred_at); no amounts, no ids.
- Concurrency test: 10 threads x withdraw 20.00 from 100.00 -> exactly 5 x 201 and 5 x 422,
  balance 0.00. Also a 20-transfer test in both directions: no negative balance, total kept.
- Verified the test is meaningful with a mutation run on a scratch copy: with the
  BEGIN IMMEDIATE lock removed (and a 20 ms sleep after the balance read), more than 5
  withdrawals succeed and the test fails. With the lock, 30/30 runs passed.
- Mistake caught: I first summed balances with float() in the concurrency test; switched to
  Decimal. I also wrote a command that would have run `git checkout app/ledger.py` to undo the
  mutation; the auto-mode safety check blocked it, because it would have discarded the
  uncommitted step-7 code. Redid the mutation on a scratch copy instead.
- Not done: soft-duplicate flag for transfers; pagination of the transaction list.
