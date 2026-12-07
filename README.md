# Tenant Ledger (Python 3.11+, FastAPI, SQLite)
Install: `python3.11 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`
Seed two demo firms and print their API keys: `python -m scripts.seed` (DB file from `LEDGER_DB`, default `ledger.db`)
Run: `uvicorn app.main:app --reload`, send a seeded key as the `X-API-Key` header; API docs at http://localhost:8000/docs
Test: `pytest`
