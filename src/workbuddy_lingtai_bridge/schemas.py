from __future__ import annotations

WORKBUDDY_TOOL_SCHEMAS = {
    "submit_task": {
        "type": "object",
        "additionalProperties": False,
        "required": ["objective"],
        "properties": {
            "objective": {"type": "string", "minLength": 1, "maxLength": 8000},
            "constraints": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 1200}},
            "deliverables": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 1200}},
            "stop_conditions": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 1200}},
            "idempotency_key": {"type": "string", "maxLength": 200},
        },
    },
    "get_task_status": {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id"],
        "properties": {"task_id": {"type": "string", "pattern": "^wb-[0-9a-f]{32}$"}},
    },
    "request_task_cancel": {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id"],
        "properties": {
            "task_id": {"type": "string", "pattern": "^wb-[0-9a-f]{32}$"},
            "reason": {"type": "string", "maxLength": 1000},
        },
    },
    "get_task_result": {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id"],
        "properties": {"task_id": {"type": "string", "pattern": "^wb-[0-9a-f]{32}$"}},
    },
}

_TASK_ID = {"type": "string", "pattern": "^wb-[0-9a-f]{32}$"}
_DIGEST = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
_VERSION = {"type": "integer", "minimum": 1, "maximum": 1000000}
_REASONING = {"type": "string", "minLength": 1, "maxLength": 1200}


def _input(required: list[str], properties: dict) -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def _branch(action: str, input_schema: dict) -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["action", "input", "reasoning"],
        "properties": {
            "action": {"const": action},
            "input": input_schema,
            "reasoning": _REASONING,
        },
    }


LINGTAI_SCHEMA = {
    "type": "object",
    "oneOf": [
        _branch("check", _input([], {})),
        _branch("read", _input(["task_id"], {"task_id": _TASK_ID, "expected_digest": _DIGEST})),
        _branch("claim", _input(["task_id", "expected_version"], {"task_id": _TASK_ID, "expected_version": _VERSION})),
        _branch(
            "progress",
            _input(
                ["task_id", "expected_version", "state", "summary"],
                {
                    "task_id": _TASK_ID,
                    "expected_version": _VERSION,
                    "state": {"type": "string", "enum": ["running", "waiting_human"]},
                    "summary": {"type": "string", "minLength": 1, "maxLength": 1200},
                },
            ),
        ),
        _branch(
            "complete",
            _input(
                ["task_id", "expected_version", "result"],
                {
                    "task_id": _TASK_ID,
                    "expected_version": _VERSION,
                    "result": {"type": "string", "minLength": 1, "maxLength": 12000},
                    "evidence": {"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 1200}},
                },
            ),
        ),
        _branch(
            "fail",
            _input(
                ["task_id", "expected_version", "reason"],
                {
                    "task_id": _TASK_ID,
                    "expected_version": _VERSION,
                    "reason": {"type": "string", "minLength": 1, "maxLength": 1200},
                },
            ),
        ),
        _branch("ack_cancel", _input(["task_id", "expected_version"], {"task_id": _TASK_ID, "expected_version": _VERSION})),
        _branch("manual", _input([], {})),
    ]
}

DANGEROUS_SCHEMA_KEYS = {
    "target_path",
    "path",
    "target_agent",
    "child_agent",
    "model",
    "provider",
    "tool",
    "channel",
    "shell_command",
    "command",
    "url",
    "credential",
    "authorization",
    "result_path",
    "ttl",
}
