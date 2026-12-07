"""Domain error that main.py renders as {"error": "<code>", "detail": ...}."""


class ApiError(Exception):
    def __init__(self, status_code: int, error: str, detail: object = None) -> None:
        super().__init__(error)
        self.status_code = status_code
        self.error = error
        self.detail = detail
