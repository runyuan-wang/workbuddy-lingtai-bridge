from __future__ import annotations

import hashlib
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import BridgeError
from .jsonio import atomic_write_json, canonical_bytes, read_json
from .locks import FileLock
from .safety import MAX_RESULT, reject_secret_tree, reject_extra, require_str, optional_str, optional_str_list

TASK_RE = re.compile(r"^wb-[0-9a-f]{32}$")
ACTIVE = {"claimed", "running", "waiting_human"}
TERMINAL = {"cancelled", "succeeded", "failed"}
NONTERMINAL = {"submitted", "claimed", "running", "waiting_human", "cancel_requested"}
ALLOWED_STATES = NONTERMINAL | TERMINAL
STATE_DIGEST_FIELD = "state_digest"
MAX_VERSION = 1_000_000


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Spool:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        configured = Path(root).expanduser()
        if configured.exists() and configured.is_symlink():
            raise BridgeError("spool_invalid", "spool root must not be a symlink")
        configured.mkdir(parents=True, exist_ok=True)
        os.chmod(configured, 0o700)
        self.root = configured.resolve(strict=False)
        self.tasks = self.root / "tasks"
        self.idem = self.root / "idempotency"
        self.locks = self.root / "locks"
        self.notifications = self.root / "notifications.json"
        for d in (self.tasks, self.idem, self.locks):
            if d.exists() and d.is_symlink():
                raise BridgeError("spool_invalid", "spool layout must not contain symlink directories")
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)

    def _task_dir(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not TASK_RE.fullmatch(task_id):
            raise BridgeError("unknown_task", "unknown task")
        path = self.tasks / task_id
        resolved_parent = path.parent.resolve(strict=False)
        if resolved_parent != self.tasks.resolve(strict=False):
            raise BridgeError("path_rejected", "unsafe task path")
        return path

    def _state_path(self, task_id: str) -> Path:
        d = self._task_dir(task_id)
        if d.exists() and d.is_symlink():
            raise BridgeError("path_rejected", "unsafe task path")
        return d / "state.json"

    def _task_lock(self, task_id: str) -> FileLock:
        return FileLock(self.locks / f"{task_id}.lock")

    def _global_lock(self) -> FileLock:
        return FileLock(self.locks / "global.lock")

    def notification_lock(self) -> FileLock:
        return FileLock(self.locks / "notifications.lock")

    def _idem_path(self, idem_key: str) -> Path:
        safe = sha256_hex(require_str(idem_key, "idempotency_key", max_len=200).encode("utf-8"))
        return self.idem / f"{safe}.json"

    def submit(self, args: dict[str, Any]) -> dict[str, Any]:
        reject_extra(args, {"objective", "constraints", "deliverables", "stop_conditions", "idempotency_key"})
        request = {
            "objective": require_str(args.get("objective"), "objective"),
            "constraints": optional_str_list(args, "constraints"),
            "deliverables": optional_str_list(args, "deliverables"),
            "stop_conditions": optional_str_list(args, "stop_conditions"),
        }
        reject_secret_tree(request)
        request_digest = sha256_hex(canonical_bytes(request))
        idem_key = optional_str(args.get("idempotency_key"), "idempotency_key", max_len=200)
        with self._global_lock():
            if idem_key:
                idem_path = self._idem_path(idem_key)
                if idem_path.exists():
                    record = read_json(idem_path)
                    if record.get("request_digest") == request_digest:
                        state = self._load(record["task_id"])
                        return self._public_status(state, deduplicated=True)
                    raise BridgeError("idempotency_conflict", "idempotency key is bound to different request bytes")
            task_id = f"wb-{secrets.token_hex(16)}"
            created = now_iso()
            entry = self._history_entry(
                actor="workbuddy",
                prior_status=None,
                new_status="submitted",
                prior_hash="0" * 64,
                summary="submitted",
                version=1,
                timestamp=created,
            )
            state = {
                "schema_version": 1,
                "task_id": task_id,
                "request": request,
                "request_digest": request_digest,
                "status": "submitted",
                "version": 1,
                "created_at": created,
                "updated_at": created,
                "owner": None,
                "public_progress": "submitted",
                "result": None,
                "evidence": [],
                "history": [entry],
            }
            d = self._task_dir(task_id)
            d.mkdir(mode=0o700)
            self._write_state(task_id, state)
            if idem_key:
                atomic_write_json(self._idem_path(idem_key), {"task_id": task_id, "request_digest": request_digest})
            return self._public_status(state)

    def get_status(self, args: dict[str, Any]) -> dict[str, Any]:
        reject_extra(args, {"task_id"})
        return self._public_status(self._load(require_str(args.get("task_id"), "task_id", max_len=40)))

    def get_result(self, args: dict[str, Any]) -> dict[str, Any]:
        reject_extra(args, {"task_id"})
        state = self._load(require_str(args.get("task_id"), "task_id", max_len=40))
        if state["status"] not in TERMINAL:
            raise BridgeError("not_terminal", "result is available only after terminal state")
        return {
            "status": "ok",
            "task_id": state["task_id"],
            "task_status": state["status"],
            "version": state["version"],
            "request_digest": state["request_digest"],
            "result": state.get("result"),
            "evidence": state.get("evidence", []),
        }

    def request_cancel(self, args: dict[str, Any]) -> dict[str, Any]:
        reject_extra(args, {"task_id", "reason"})
        task_id = require_str(args.get("task_id"), "task_id", max_len=40)
        reason = optional_str(args.get("reason"), "reason", max_len=1000) or "cancel requested"
        with self._task_lock(task_id):
            state = self._load(task_id)
            if state["status"] == "submitted":
                state = self._transition(state, "workbuddy", "cancelled", reason, result={"cancelled": True})
                self._write_state(task_id, state)
            elif state["status"] in {"claimed", "running", "waiting_human"}:
                state = self._transition(state, "workbuddy", "cancel_requested", reason)
                self._write_state(task_id, state)
            elif state["status"] == "cancel_requested":
                pass
            else:
                raise BridgeError("terminal_task", "task is already terminal")
            return self._public_status(state)

    def check(self) -> dict[str, Any]:
        items = []
        for p in sorted(self.tasks.glob("wb-*/state.json"))[:200]:
            try:
                state = self._load(p.parent.name)
            except BridgeError:
                continue
            if state["status"] in NONTERMINAL:
                items.append({
                    "task_id": state["task_id"],
                    "request_digest": state["request_digest"],
                    "status": state["status"],
                    "version": state["version"],
                })
        return {"status": "ok", "tasks": items[:50]}

    def read_task(self, args: dict[str, Any]) -> dict[str, Any]:
        reject_extra(args, {"task_id", "expected_digest"})
        state = self._load(require_str(args.get("task_id"), "task_id", max_len=40))
        expected = optional_str(args.get("expected_digest"), "expected_digest", max_len=64)
        if expected and expected != state["request_digest"]:
            raise BridgeError("digest_mismatch", "request digest mismatch")
        return {
            "status": "ok",
            "task_id": state["task_id"],
            "version": state["version"],
            "request_digest": state["request_digest"],
            "proposal": state["request"],
            "authority": "external_proposal_not_authorization",
        }

    def mutate_lingtai(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if action == "claim":
            reject_extra(args, {"task_id", "expected_version"})
            return self._cas(args, "lingtai", allowed={"submitted"}, new_status="claimed", summary="claimed", owner="lingtai")
        if action == "progress":
            reject_extra(args, {"task_id", "expected_version", "state", "summary"})
            desired = require_str(args.get("state"), "state", max_len=20)
            if desired not in {"running", "waiting_human"}:
                raise BridgeError("schema_invalid", "state must be running or waiting_human")
            return self._cas(args, "lingtai", allowed={"claimed", "running", "waiting_human"}, new_status=desired, summary=require_str(args.get("summary"), "summary", max_len=1200))
        if action == "complete":
            reject_extra(args, {"task_id", "expected_version", "result", "evidence"})
            result = require_str(args.get("result"), "result", max_len=MAX_RESULT)
            evidence = optional_str_list(args, "evidence")[:10]
            return self._cas(args, "lingtai", allowed=ACTIVE, new_status="succeeded", summary="completed", result=result, evidence=evidence)
        if action == "fail":
            reject_extra(args, {"task_id", "expected_version", "reason"})
            return self._cas(args, "lingtai", allowed=ACTIVE, new_status="failed", summary=require_str(args.get("reason"), "reason", max_len=1200), result=None)
        if action == "ack_cancel":
            reject_extra(args, {"task_id", "expected_version"})
            return self._cas(args, "lingtai", allowed={"cancel_requested"}, new_status="cancelled", summary="cancel acknowledged", result={"cancelled": True})
        raise BridgeError("unknown_action", "unknown action")

    def _cas(self, args: dict[str, Any], actor: str, *, allowed: set[str], new_status: str, summary: str, owner: str | None = None, result: Any = None, evidence: list[str] | None = None) -> dict[str, Any]:
        task_id = require_str(args.get("task_id"), "task_id", max_len=40)
        expected = args.get("expected_version")
        if type(expected) is not int or expected < 1 or expected > MAX_VERSION:
            raise BridgeError("schema_invalid", "expected_version must be a positive bounded integer")
        with self._task_lock(task_id):
            state = self._load(task_id)
            if state["version"] != expected:
                raise BridgeError("stale_version", "expected_version is stale")
            if state["status"] not in allowed:
                raise BridgeError("invalid_transition", "transition is not allowed")
            state = self._transition(state, actor, new_status, summary, owner=owner, result=result, evidence=evidence)
            self._write_state(task_id, state)
            return self._public_status(state)

    def _transition(self, state: dict[str, Any], actor: str, new_status: str, summary: str, *, owner: str | None = None, result: Any = None, evidence: list[str] | None = None) -> dict[str, Any]:
        reject_secret_tree({"summary": summary, "result": result, "evidence": evidence or []})
        prior = state["status"]
        version = state["version"] + 1
        ts = now_iso()
        entry = self._history_entry(actor=actor, prior_status=prior, new_status=new_status, prior_hash=state["history"][-1]["entry_hash"], summary=summary, version=version, timestamp=ts)
        state = dict(state)
        state["status"] = new_status
        state["version"] = version
        state["updated_at"] = ts
        if owner is not None:
            state["owner"] = owner
        state["public_progress"] = summary
        if result is not None or new_status in {"succeeded", "failed", "cancelled"}:
            state["result"] = result
        if evidence is not None:
            state["evidence"] = evidence
        state["history"] = [*state["history"], entry]
        return state

    def _history_entry(self, *, actor: str, prior_status: str | None, new_status: str, prior_hash: str, summary: str, version: int, timestamp: str) -> dict[str, Any]:
        base = {
            "actor": actor,
            "prior_status": prior_status,
            "new_status": new_status,
            "prior_entry_hash": prior_hash,
            "summary": summary,
            "version": version,
            "timestamp": timestamp,
        }
        return {**base, "entry_hash": sha256_hex(canonical_bytes(base))}

    def _load(self, task_id: str) -> dict[str, Any]:
        path = self._state_path(task_id)
        if not path.exists() or path.is_symlink():
            raise BridgeError("unknown_task", "unknown task")
        try:
            state = read_json(path)
        except Exception:
            raise BridgeError("state_tampered", "stored task state is invalid") from None
        self._validate_state(state)
        return state

    def _validate_state(self, state: Any) -> None:
        if not isinstance(state, dict):
            raise BridgeError("state_tampered", "stored task state is invalid")
        recorded_digest = state.get(STATE_DIGEST_FIELD)
        if not isinstance(recorded_digest, str):
            raise BridgeError("state_tampered", "stored task state is invalid")
        unsigned = dict(state)
        unsigned.pop(STATE_DIGEST_FIELD, None)
        if sha256_hex(canonical_bytes(unsigned)) != recorded_digest:
            raise BridgeError("state_tampered", "stored task state is invalid")
        task_id = state.get("task_id")
        if not isinstance(task_id, str) or not TASK_RE.fullmatch(task_id):
            raise BridgeError("state_tampered", "stored task state is invalid")
        if state.get("status") not in ALLOWED_STATES or type(state.get("version")) is not int:
            raise BridgeError("state_tampered", "stored task state is invalid")
        request = state.get("request")
        if sha256_hex(canonical_bytes(request)) != state.get("request_digest"):
            raise BridgeError("state_tampered", "stored task state is invalid")
        hist = state.get("history")
        if not isinstance(hist, list) or len(hist) != state["version"]:
            raise BridgeError("state_tampered", "stored task state is invalid")
        prior_hash = "0" * 64
        prior_status: str | None = None
        for idx, entry in enumerate(hist, start=1):
            if not isinstance(entry, dict):
                raise BridgeError("state_tampered", "stored task state is invalid")
            expected = dict(entry)
            entry_hash = expected.pop("entry_hash", None)
            if expected.get("prior_entry_hash") != prior_hash or expected.get("prior_status") != prior_status or expected.get("version") != idx:
                raise BridgeError("state_tampered", "stored task state is invalid")
            if sha256_hex(canonical_bytes(expected)) != entry_hash:
                raise BridgeError("state_tampered", "stored task state is invalid")
            prior_hash = entry_hash
            prior_status = entry.get("new_status")
        if prior_status != state["status"]:
            raise BridgeError("state_tampered", "stored task state is invalid")

    def _write_state(self, task_id: str, state: dict[str, Any]) -> None:
        unsigned = dict(state)
        unsigned.pop(STATE_DIGEST_FIELD, None)
        signed = {**unsigned, STATE_DIGEST_FIELD: sha256_hex(canonical_bytes(unsigned))}
        atomic_write_json(self._state_path(task_id), signed)

    def _public_status(self, state: dict[str, Any], *, deduplicated: bool = False) -> dict[str, Any]:
        out = {
            "status": "ok",
            "task_id": state["task_id"],
            "task_status": state["status"],
            "version": state["version"],
            "request_digest": state["request_digest"],
            "created_at": state["created_at"],
            "updated_at": state["updated_at"],
            "progress": state["public_progress"],
        }
        if deduplicated:
            out["deduplicated"] = True
        return out
