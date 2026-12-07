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
Each one was flagged in that step's summary; I approved it before committing.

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
| Final review: its regexes used `match` + `$`, so `client_ref` `"C-1\n"` was accepted | Switched to `fullmatch`, added tests |
| Final review: an extreme `known_at` caused a plain-text 500 | 422 `invalid_known_at`, plus a catch-all handler (500 / 503 in the standard error shape) |
| Final review: audit rows were written but nobody could read them | Added `GET /audit` (reader/writer, own firm only) |

**My own corrections:** I told it never to commit. The working rules below are the standard I
hold it to; in a final pass the repo was brought in line with them (exact `==` pins, clean
`ruff`, `pip-audit` with no known vulnerabilities in the pinned dependencies).

## Working rules (apply to every step)

SCOPE
- Build only what the current step asks for. No extra features, layers, abstractions, config options or "future-proofing".
- Prefer the simplest code that is correct. If two approaches work, pick the one with fewer moving parts.

DECISIONS
- All business rules are defined in CLAUDE.md. Follow them exactly.
- If something is not covered there (e.g. a validation rule, an edge case, an error code, who may access what), STOP and ask me. Do not choose a business behaviour yourself.
- Technical choices that don't change behaviour (naming, helper structure) you may make, but mention them in your summary.

EVIDENCE, NOT ASSUMPTIONS
- Never state that something works, passes or is safe unless you have just run it and seen the output.
- Before reporting a step as done: run the FULL test suite (`pytest -q`), not just the new tests, and paste the summary line.
- If a library behaviour matters (e.g. how pydantic parses Decimal, how sqlite3 handles transactions), verify it with a quick test or the installed version's docs. Don't rely on memory.
- If a test fails, fix the cause. Never weaken, skip or delete a test to make it pass without asking me.

NO REGRESSIONS
- Do not change existing behaviour, endpoints, response shapes or tests unless the step requires it. If it does, say exactly what changed and why.
- Every step must leave all previously passing tests passing.

DEPENDENCIES
- Use current stable releases, pinned with `==` in requirements.txt. Only add a dependency if the stdlib can't reasonably do the job.
- After installing or changing dependencies, run `pip-audit -r requirements.txt` and show the result. If anything is flagged, tell me before continuing.

CODE STANDARDS
- Python 3.11+, type hints on all application functions (`app/`, `scripts/`), PEP 8
  (run `ruff check .` and fix the findings).
- Parameterised SQL only; never build SQL with f-strings or string concatenation from input.
- No secrets or raw API keys in code or logs; only hashes are stored.
- Clear names, small functions, comments only where the "why" isn't obvious.
- Handle errors explicitly; never use a bare `except:` or silently swallow an exception.

REPORTING (end of every step)
1. What changed (files, briefly)
2. Any decision I need to know about, or any question for me
3. The `pytest -q` summary line and, if dependencies changed, the `pip-audit` result
4. The files to stage and the commit message to use (I commit myself)


## How I checked its work
- **185 pytest tests**: money edge cases, tenant isolation, idempotency, reversals, as-of and
  known-at balances, summaries, transfers, audit, role checks, error shape, concurrency.
- **The concurrency test catches the race:** with the write lock removed, more than 5 of the 10
  parallel withdrawals succeed and the test fails. With the lock, it passed 30 of 30 runs.
- **Queries use the index**: `EXPLAIN QUERY PLAN` for balance and summary.
- **README works from scratch**: fresh clone, fresh virtualenv, seed, run, `/health`, pytest.
