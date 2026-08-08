from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from .errors import BridgeError
from .jsonio import atomic_write_json, read_json
from .spool import Spool

PushFn = Callable[..., bool]


def import_push_inbox_event() -> PushFn:
    try:
        from lingtai.services.mcp_licc import push_inbox_event
    except Exception:
        return lambda *_args, **_kwargs: False
    return push_inbox_event


def event_id(task_id: str, state: str, version: int) -> str:
    return f"workbuddy-{task_id}-{state}-v{version}"


def scan_and_notify(spool: Spool, push: PushFn | None = None) -> dict[str, Any]:
    push = push or import_push_inbox_event()
    cursor_path = spool.notifications
    with spool.notification_lock():
        try:
            cursor = read_json(cursor_path) if cursor_path.exists() else {}
        except Exception:
            cursor = {}
        attempted = 0
        pushed = 0
        for item in spool.check()["tasks"]:
            if item["status"] not in {"submitted", "cancel_requested"}:
                continue
            key = f"{item['task_id']}:{item['status']}:{item['version']}"
            if cursor.get(key) is True:
                continue
            body = json.dumps(
                {
                    "task_id": item["task_id"],
                    "request_digest": item["request_digest"],
                    "state": item["status"],
                    "version": item["version"],
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            attempted += 1
            ok = push(
                "workbuddy",
                f"WorkBuddy bridge task {item['status']}",
                body,
                metadata={
                    "conversation_ref": item["task_id"],
                    "message_ref": item["task_id"],
                    "platform": "workbuddy",
                },
                wake=True,
                event_id=event_id(item["task_id"], item["status"], item["version"]),
            )
            if ok:
                cursor[key] = True
                atomic_write_json(cursor_path, cursor)
                pushed += 1
    return {"attempted": attempted, "pushed": pushed}


def require_reasoning(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 1200:
        raise BridgeError("schema_invalid", "reasoning must be a bounded non-empty string")
    return value
