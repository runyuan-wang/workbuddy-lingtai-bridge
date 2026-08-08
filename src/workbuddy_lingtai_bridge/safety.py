from __future__ import annotations

import re
from typing import Any

from .errors import BridgeError

MAX_TEXT = 8000
MAX_ITEM = 1200
MAX_ITEMS = 20
MAX_RESULT = 12000

_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", re.I),
    re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{12,}", re.I),
    re.compile(r"\b(api[_-]?key|password|passwd|token|secret)\s*[:=]\s*\\?['\"]?[^\s,'\"]{8,}", re.I),
    re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|xox[baprs]-[A-Za-z0-9-]{16,})\b", re.I),
    re.compile(r"\b(AKIA|ASIA)[A-Z0-9]{16}\b"),
]


def reject_extra(data: dict[str, Any], allowed: set[str]) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise BridgeError("schema_extra_fields", "request contains unsupported fields")


def require_str(value: Any, field: str, *, max_len: int = MAX_TEXT, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise BridgeError("schema_invalid", f"{field} must be a string")
    if not allow_empty and not value.strip():
        raise BridgeError("schema_invalid", f"{field} must be non-empty")
    if len(value) > max_len:
        raise BridgeError("schema_invalid", f"{field} is too long")
    reject_secret_text(value)
    return value


def optional_str(value: Any, field: str, *, max_len: int = MAX_ITEM) -> str | None:
    if value is None:
        return None
    return require_str(value, field, max_len=max_len, allow_empty=True)


def optional_str_list(data: dict[str, Any], field: str) -> list[str]:
    value = data.get(field, [])
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise BridgeError("schema_invalid", f"{field} must be a bounded array")
    return [require_str(item, field, max_len=MAX_ITEM) for item in value]


def reject_secret_text(text: str) -> None:
    for pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise BridgeError("secret_rejected", "input appears to contain secret-bearing text")


def reject_secret_tree(value: Any) -> None:
    if isinstance(value, str):
        reject_secret_text(value)
    elif isinstance(value, dict):
        for child in value.values():
            reject_secret_tree(child)
    elif isinstance(value, list):
        for child in value:
            reject_secret_tree(child)
