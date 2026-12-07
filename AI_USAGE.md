# AI usage

## Tool
Claude Code (terminal, model Claude Opus 5.5). It wrote the code, tests and docs and ran pytest.
It never committed: after each step it gave me the file list and a commit message, and I committed.

## How I used it
1. **Design first.** I wrote the key decisions myself (integer minor units, firm_id only from
   the API key, 404 not 403, append-only triggers, reversals, BEGIN IMMEDIATE, idempotent
   imports, audit in the same transaction) and saved them as `CLAUDE.md` so it kept the context.
2. **One small step per prompt**, each with the exact behaviour and the tests I wanted:
   scaffold → auth/schema → single transaction → import → reversals → balances/summary →
   transfers/support/concurrency → docs. Pytest had to pass before every commit.
3. **Explain every decision.** After each step it listed what it decided and why, so I can
   defend every line.

## What it added that I kept
| Suggestion | Why it matters |
|---|---|
| DB guards: composite FK `(client_id, firm_id)`, sign-matches-type CHECK | Isolation and money stay correct even if app code has a bug |
| Refuse JSON floats; strict amount format | `10.5` is already a binary float when Python sees it; `Decimal()` accepts `"1e3"`, `"NaN"` |
| Max amount (10^15 minor units) | A huge amount would overflow SQLite's 64-bit integer (500 error) |
| Claim the Idempotency-Key before processing | Two identical imports at the same time cannot both run |
| Fixed-width UTC timestamps | `known_at` is compared with `recorded_at` as text |
| Block reversing one transfer leg | Reversing only one side would break the transfer |

## Corrected / rejected
| What went wrong | Fix |
|---|---|
| A non-text `currency` (e.g. a list) would crash with a 500 | Added a type check before the lookup |
| Its "UNIQUE(reverses_id) guard" test failed: the overdraft check fired first | Test now reverses a withdrawal |
| It used `float()` to add balances in a test | Replaced with `Decimal` |
| It tried `git checkout app/ledger.py` to undo a temporary change, which would have deleted uncommitted work (blocked by Claude Code's safety check) | Ran that experiment on a scratch copy instead |
| Import rows commit one by one, so a crash mid-import leaves the key stuck | Accepted for now; fix noted in NOTES.md (one transaction, SAVEPOINT per row) |

**My own corrections:** I told it never to commit.
<!-- TODO(me): add, honestly, where you overruled, simplified or fixed its output. Delete this line after. -->

## How I checked its work
- **171 pytest tests**: money edge cases, tenant isolation, idempotency, reversals, as-of and
  known-at balances, summaries, transfers, role checks, concurrency.
- **The concurrency test catches the race:** with the write lock removed, more than 5 of the 10
  parallel withdrawals succeed and the test fails. With the lock, it passed 30 of 30 runs.
- **Queries use the index**: `EXPLAIN QUERY PLAN` for balance and summary.
- **README works from scratch**: fresh clone, fresh virtualenv, seed, run, `/health`, pytest.
