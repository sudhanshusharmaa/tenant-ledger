# The Tenant Ledger Challenge — agent context

1-hour backend take-home. Small incremental steps, one step at a time.

## The challenge
A multi-tenant money-movement ledger. Several advisory firms (tenants) share the platform. Each firm
records deposits, withdrawals, fees and transfers for its own clients. Clients are identified only by
an opaque reference (client_ref), never by name. One firm must NEVER see another firm's data.

Problems to solve:
1. Bulk imports contain bad rows (negative amounts, unknown currencies, future dates, missing
   fields); currently one bad row blocks the whole file. Files are often re-sent after failures.
2. The same transaction is sometimes recorded twice.
3. Advisors need "balance at a past date" (e.g. last quarter-end).
4. Compliance needs "who changed what, and when" (audit trail).
5. Mistakes must be corrected, but history can never be rewritten or deleted.
6. Monthly summaries (inflows, outflows, fees, net change) must be fast.
7. Support staff need a minimal view of a client account.

Scoring: money correctness 25, tenant isolation + concurrency safety 20, judgment 20, tests 15,
design/audit/code clarity 15, NOTES/AI_USAGE 5.

Deliverables: README.md (how to run app + tests, 5 lines or fewer), NOTES.md (10 lines or fewer),
AI_USAGE.md, pytest tests, small incremental git commits within 60 minutes.

## Stack (fixed)
- Python 3.11+, FastAPI, pydantic v2, stdlib sqlite3 (NO ORM: raw SQL, so every query is explicit
  and explainable), pytest, httpx (for TestClient).
- requirements.txt with pinned major versions.

## Project layout
```
app/
  main.py      # FastAPI app, routes, exception handlers
  db.py        # connection factory, schema DDL, triggers, init_db(), transaction helper
  auth.py      # API key -> AuthContext(firm_id, role, actor) dependency, role checks
  schemas.py   # pydantic request/response models
  ledger.py    # business logic: validation, record txn, import, reverse, balance, summary, audit
  money.py     # currency exponents, Decimal <-> minor units, validation
tests/
  conftest.py  # temp-file DB per test, two seeded firms with keys for each role, client fixture
  test_*.py
scripts/seed.py  # creates demo firms + prints API keys
```

## Core design decisions (follow exactly)

### MONEY
- Never use float. Parse amounts with Decimal; store as INTEGER minor units (amount_minor).
- Currency allowlist with exponents: USD 2, EUR 2, GBP 2, INR 2, JPY 0. Reject unknown currencies
  and amounts with more decimal places than the exponent allows.
- Input amounts must be > 0. The SIGN comes from the type: deposit +, transfer_in +,
  withdrawal -, fee -, transfer_out -. Stored amount_minor is SIGNED, so balance = SUM(amount_minor).
- Balances and summaries are ALWAYS grouped per currency. Never sum across currencies.

### TENANCY & AUTH
- Header X-API-Key. Store only the sha256 hash of keys. Each key maps to (firm_id, role, name).
- Roles: writer (read + write), reader (read only), support (support-view only).
- firm_id comes ONLY from the API key, never from request body/query/path.
- Every SQL query touching tenant data filters by firm_id.
- Accessing another firm's client or transaction returns 404 (not 403), so existence is not leaked.
- Missing/invalid key -> 401. Wrong role -> 403.

### LEDGER (append-only)
- Tables: firms, api_keys, clients, transactions, import_batches, audit_log.
- clients: UNIQUE(firm_id, client_ref). client_ref must match ^[A-Za-z0-9_-]{1,64}$.
  Clients are auto-created on first transaction.
- transactions columns: id, firm_id, client_id, type
  (deposit|withdrawal|fee|transfer_in|transfer_out|reversal), amount_minor (signed int), currency,
  occurred_at (date), recorded_at (UTC timestamp), external_id (nullable), reverses_id (nullable FK),
  transfer_id (nullable), reason (nullable), possible_duplicate (bool), created_by.
- UNIQUE(firm_id, external_id) where external_id is not null. UNIQUE(reverses_id) so a transaction
  can be reversed at most once.
- Index on (firm_id, client_id, currency, occurred_at).
- SQLite triggers that RAISE(ABORT) on UPDATE or DELETE of transactions and audit_log.
  History cannot be rewritten.
- Corrections = reversal: a new row of type 'reversal' with negated amount, same client/currency,
  occurred_at = original's occurred_at, recorded_at = now, reverses_id = original id, required
  reason. Cannot reverse a reversal. Cannot reverse twice.

### VALIDATION (per row)
- Required: client_ref, type, amount, currency, occurred_at. Optional: external_id (max 128 chars).
- type must be deposit|withdrawal|fee (transfers have their own endpoint).
- occurred_at must not be in the future (UTC date).
- Overdraft rule: an entry that decreases a balance (withdrawal, fee, transfer_out, reversal of an
  inflow) must not make the client's CURRENT total balance in that currency negative -> reject with
  reason "insufficient_funds".

### DUPLICATES
- Hard: same external_id within a firm -> status "duplicate" (not an error, not inserted).
- Soft: no external_id but an existing row with same client, type, amount, currency, occurred_at ->
  insert but set possible_duplicate = true and report it.

### IDEMPOTENT IMPORTS
- POST /imports requires header Idempotency-Key. Store (firm_id, idempotency_key, request_hash,
  result_json).
- Same key + same payload -> return the stored result, insert nothing.
- Same key + different payload -> 409.
- Each row is processed in its own DB transaction, so bad rows never block good ones.
  Max 1000 rows per import (else 413).
- Response: {batch_id, accepted, rejected, duplicates, rows: [{index, status:
  accepted|rejected|duplicate, transaction_id?, errors?, possible_duplicate?}]}.

### CONCURRENCY
- One sqlite3 connection per request, isolation_level=None, PRAGMA foreign_keys=ON,
  PRAGMA journal_mode=WAL, busy_timeout=5000.
- All writes go through a helper that runs BEGIN IMMEDIATE ... COMMIT/ROLLBACK, so the balance
  check and insert are atomic and writers are serialised.

### AUDIT
- Every write (transaction create, import, reversal, transfer) inserts an audit_log row
  (firm_id, actor = key name, action, entity, entity_id, details_json, at) in the SAME DB
  transaction as the change.

### ERRORS
- Consistent JSON error shape: {"error": "<code>", "detail": ...}.

## Working rules for the agent
- Work ONLY on the step the user gives. Keep changes small.
- After each step: run pytest and make sure everything passes.
- **NEVER run `git commit` (or `git add`/push).** Instead, at the end of each step, tell the user
  exactly which files to `git add` and give a ready-to-use commit message
  (e.g. "feat: bulk import with per-row validation"). One commit per step, more if natural.
- Keep code simple and readable. The user must be able to explain every line. No clever
  abstractions, no unused code.
- Briefly tell the user what was done and any decision they should know for the interview.
- Keep a running list in AI_NOTES_DRAFT.md of notable things the agent suggested and any place
  where it was unsure. The user will use it to write AI_USAGE.md.
