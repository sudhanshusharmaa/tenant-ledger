# Tenant Ledger
Install: `python3.11 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`
Run: `uvicorn app.main:app --reload` (SQLite file from `LEDGER_DB`, default `ledger.db`)
Seed demo firms and print their API keys: `python -m scripts.seed`
Test: `pytest`
