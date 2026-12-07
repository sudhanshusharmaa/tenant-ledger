"""FastAPI app: routes and exception handlers."""

from fastapi import FastAPI

app = FastAPI(title="Tenant Ledger")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
