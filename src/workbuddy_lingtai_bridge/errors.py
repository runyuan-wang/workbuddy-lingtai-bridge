from __future__ import annotations


class BridgeError(Exception):
    """Safe, public bridge error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


def error_result(exc: BridgeError) -> dict[str, object]:
    return {"status": "error", "error_code": exc.code, "message": exc.message}
