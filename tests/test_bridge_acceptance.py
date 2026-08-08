from __future__ import annotations

import asyncio
import contextlib
import io
import json
import multiprocessing
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

PKG = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG / "src"))

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
try:
    from lingtai.services.mcp_registry import validate_record
except Exception:  # pragma: no cover - dependency contract is checked by tests.
    validate_record = None

from workbuddy_lingtai_bridge.errors import BridgeError
from workbuddy_lingtai_bridge.jsonio import canonical_bytes, read_json
from workbuddy_lingtai_bridge.licc import scan_and_notify
from workbuddy_lingtai_bridge.schemas import DANGEROUS_SCHEMA_KEYS, LINGTAI_SCHEMA, WORKBUDDY_TOOL_SCHEMAS
from workbuddy_lingtai_bridge.server import watch_notifications_forever
from workbuddy_lingtai_bridge.spool import Spool, sha256_hex

PY = Path(sys.executable)
def parse_result(result):
    return json.loads(result.content[0].text)


def submit(spool: Spool, **kwargs):
    return spool.submit({"objective": "Summarize synthetic local notes", **kwargs})


def mp_submit_worker(root: str, queue) -> None:
    try:
        result = Spool(root).submit({"objective": "multiprocess same request", "idempotency_key": "same-mp"})
        queue.put(("ok", result["task_id"]))
    except Exception as e:
        queue.put(("err", type(e).__name__))


def mp_claim_worker(root: str, task_id: str, queue) -> None:
    try:
        result = Spool(root).mutate_lingtai("claim", {"task_id": task_id, "expected_version": 1})
        queue.put(("ok", result["version"]))
    except BridgeError as e:
        queue.put(("err", e.code))
    except Exception as e:
        queue.put(("err", type(e).__name__))


def mp_notify_worker(root: str, queue) -> None:
    def push(*_args, **kwargs):
        time.sleep(0.15)
        queue.put(kwargs["event_id"])
        return True

    try:
        queue.put(("scan", scan_and_notify(Spool(root), push)))
    except Exception as e:
        queue.put(("err", type(e).__name__))


class BridgeAcceptance(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def assertNoMutation(self, path: Path, fn) -> None:
        before = path.read_bytes()
        with self.assertRaises(BridgeError):
            fn()
        self.assertEqual(path.read_bytes(), before)

    def rawWriteState(self, path: Path, state: dict) -> None:
        path.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")), encoding="utf-8")

    def test_strict_schemas_reject_extra_fields_for_every_surface(self):
        s = Spool(self.tmp)
        with self.assertRaisesRegex(BridgeError, "schema_extra_fields"):
            s.submit({"objective": "x", "model": "not-allowed"})
        task = submit(s)
        task_id = task["task_id"]
        for fn, args in [
            (s.get_status, {"task_id": task_id, "path": "/tmp/x"}),
            (s.request_cancel, {"task_id": task_id, "tool": "shell"}),
            (s.get_result, {"task_id": task_id, "result_path": "/tmp/out"}),
            (s.read_task, {"task_id": task_id, "channel": "private"}),
        ]:
            with self.assertRaisesRegex(BridgeError, "schema_extra_fields"):
                fn(args)
        with self.assertRaisesRegex(BridgeError, "schema_extra_fields"):
            s.mutate_lingtai("claim", {"task_id": task_id, "expected_version": 1, "provider": "x"})

    def test_advertised_schemas_have_no_dangerous_control_fields(self):
        text = json.dumps({"workbuddy": WORKBUDDY_TOOL_SCHEMAS, "lingtai": LINGTAI_SCHEMA}, sort_keys=True)
        for key in DANGEROUS_SCHEMA_KEYS:
            self.assertNotIn(f'"{key}"', text)

    def test_lingtai_advertised_schema_has_closed_action_specific_branches(self):
        branches = LINGTAI_SCHEMA["oneOf"]
        self.assertEqual(len(branches), 8)
        actions = {branch["properties"]["action"]["const"] for branch in branches}
        self.assertEqual(actions, {"check", "read", "claim", "progress", "complete", "fail", "ack_cancel", "manual"})
        for branch in branches:
            self.assertFalse(branch["additionalProperties"])
            self.assertEqual(branch["required"], ["action", "input", "reasoning"])
            input_schema = branch["properties"]["input"]
            self.assertFalse(input_schema["additionalProperties"])
            action = branch["properties"]["action"]["const"]
            props = input_schema["properties"]
            if action in {"check", "manual"}:
                self.assertEqual(props, {})
            if action == "read":
                self.assertEqual(set(input_schema["required"]), {"task_id"})
                self.assertIn("expected_digest", props)
            if action in {"claim", "ack_cancel"}:
                self.assertEqual(set(input_schema["required"]), {"task_id", "expected_version"})
            if action == "progress":
                self.assertEqual(set(input_schema["required"]), {"task_id", "expected_version", "state", "summary"})
                self.assertEqual(props["state"]["enum"], ["running", "waiting_human"])
            if action == "complete":
                self.assertEqual(set(input_schema["required"]), {"task_id", "expected_version", "result"})
                self.assertEqual(props["result"]["maxLength"], 12000)
            if action == "fail":
                self.assertEqual(set(input_schema["required"]), {"task_id", "expected_version", "reason"})

    def test_lingtai_init_example_uses_exact_c46_activation_shape(self):
        path = Path(__file__).resolve().parents[1] / "config" / "lingtai-init-snippet.example.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("addons", config)
        self.assertNotIn("mcp_servers", config)
        entry = config["mcp"]["workbuddy_bridge"]
        self.assertEqual(entry["type"], "stdio")
        self.assertNotIn("transport", entry)
        self.assertEqual(entry["args"][2:4], ["--role", "lingtai"])

    def test_lingtai_registry_example_passes_exact_c46_validator(self):
        self.assertIsNotNone(validate_record, "lingtai c46 registry validator is required")
        path = Path(__file__).resolve().parents[1] / "config" / "lingtai-mcp-registry.example.jsonl"
        record = json.loads(path.read_text(encoding="utf-8"))
        valid, error = validate_record(record)
        self.assertTrue(valid, error)
        self.assertEqual(record["transport"], "stdio")
        self.assertEqual(record["source"], "local-agent-package")
        self.assertEqual(record["args"][2:4], ["--role", "lingtai"])

    def test_full_chain_with_licc_check_read_claim_progress_complete_result(self):
        s = Spool(self.tmp / "spool")
        task = submit(s, constraints=["synthetic only"], deliverables=["inline answer"])
        events = []

        def push(sender, subject, body, **kwargs):
            events.append({"sender": sender, "subject": subject, "body": json.loads(body), "kwargs": kwargs})
            return True

        self.assertEqual(scan_and_notify(s, push)["pushed"], 1)
        self.assertEqual(
            events[0]["body"],
            {
                "task_id": task["task_id"],
                "request_digest": task["request_digest"],
                "state": "submitted",
                "version": 1,
            },
        )
        self.assertEqual(events[0]["kwargs"]["metadata"]["message_ref"], task["task_id"])
        self.assertEqual(events[0]["kwargs"]["metadata"]["platform"], "workbuddy")
        read = s.read_task({"task_id": task["task_id"], "expected_digest": task["request_digest"]})
        self.assertEqual(read["authority"], "external_proposal_not_authorization")
        claimed = s.mutate_lingtai("claim", {"task_id": task["task_id"], "expected_version": 1})
        running = s.mutate_lingtai("progress", {"task_id": task["task_id"], "expected_version": claimed["version"], "state": "running", "summary": "working"})
        done = s.mutate_lingtai("complete", {"task_id": task["task_id"], "expected_version": running["version"], "result": "synthetic result", "evidence": ["unit evidence"]})
        self.assertEqual(done["task_status"], "succeeded")
        self.assertEqual(s.get_result({"task_id": task["task_id"]})["result"], "synthetic result")

    def test_unclaimed_and_active_cancel_paths(self):
        s = Spool(self.tmp)
        t1 = submit(s)
        self.assertEqual(s.request_cancel({"task_id": t1["task_id"], "reason": "not needed"})["task_status"], "cancelled")
        self.assertEqual(s.get_result({"task_id": t1["task_id"]})["task_status"], "cancelled")
        t2 = submit(s, idempotency_key="cancel-active")
        s.mutate_lingtai("claim", {"task_id": t2["task_id"], "expected_version": 1})
        requested = s.request_cancel({"task_id": t2["task_id"]})
        self.assertEqual(requested["task_status"], "cancel_requested")
        self.assertEqual(s.mutate_lingtai("ack_cancel", {"task_id": t2["task_id"], "expected_version": requested["version"]})["task_status"], "cancelled")

    def test_cancel_requested_cannot_be_overridden_by_success_or_failure(self):
        s = Spool(self.tmp)
        task = submit(s)
        claimed = s.mutate_lingtai("claim", {"task_id": task["task_id"], "expected_version": 1})
        requested = s.request_cancel({"task_id": task["task_id"], "reason": "stop"})
        self.assertEqual(requested["task_status"], "cancel_requested")
        path = self.tmp / "tasks" / task["task_id"] / "state.json"
        self.assertNoMutation(path, lambda: s.mutate_lingtai("complete", {"task_id": task["task_id"], "expected_version": requested["version"], "result": "late success"}))
        self.assertNoMutation(path, lambda: s.mutate_lingtai("fail", {"task_id": task["task_id"], "expected_version": requested["version"], "reason": "late fail"}))
        self.assertEqual(claimed["version"], 2)

    def test_stale_invalid_transition_and_digest_mismatch_do_not_change_bytes(self):
        s = Spool(self.tmp)
        task = submit(s)
        path = self.tmp / "tasks" / task["task_id"] / "state.json"
        self.assertNoMutation(path, lambda: s.mutate_lingtai("claim", {"task_id": task["task_id"], "expected_version": 99}))
        self.assertNoMutation(path, lambda: s.mutate_lingtai("complete", {"task_id": task["task_id"], "expected_version": 1, "result": "too early"}))
        self.assertNoMutation(path, lambda: s.read_task({"task_id": task["task_id"], "expected_digest": "0" * 64}))

    def test_bool_zero_negative_and_excessive_cas_versions_do_not_mutate(self):
        s = Spool(self.tmp)
        task = submit(s)
        path = self.tmp / "tasks" / task["task_id"] / "state.json"
        for bad in [True, False, 0, -1, 1_000_001]:
            self.assertNoMutation(path, lambda bad=bad: s.mutate_lingtai("claim", {"task_id": task["task_id"], "expected_version": bad}))

    def test_idempotency_dedupes_same_request_and_conflicts_without_mutation(self):
        s = Spool(self.tmp)
        first = submit(s, idempotency_key="same")
        second = submit(s, idempotency_key="same")
        self.assertEqual(second["task_id"], first["task_id"])
        self.assertTrue(second["deduplicated"])
        task_count = len(list((self.tmp / "tasks").glob("wb-*")))
        with self.assertRaisesRegex(BridgeError, "idempotency_conflict"):
            s.submit({"objective": "different", "idempotency_key": "same"})
        self.assertEqual(len(list((self.tmp / "tasks").glob("wb-*"))), task_count)

    def test_concurrent_submit_and_mutation_stress_preserves_valid_history(self):
        s = Spool(self.tmp)
        made = []

        def worker(i):
            slot = i % 8
            made.append(s.submit({"objective": f"task {slot}", "idempotency_key": f"k-{slot}"}))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        unique = {item["task_id"] for item in made}
        self.assertEqual(len(unique), 8)
        for task_id in unique:
            state = s._load(task_id)
            self.assertEqual(state["version"], len(state["history"]))
        task_id = next(iter(unique))
        errors = []

        def claim_once():
            try:
                s.mutate_lingtai("claim", {"task_id": task_id, "expected_version": 1})
            except BridgeError as e:
                errors.append(e.code)

        threads = [threading.Thread(target=claim_once) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(s._load(task_id)["status"], "claimed")
        self.assertEqual(errors.count("stale_version"), 11)

    def test_multiprocessing_submit_and_claim_preserve_single_winner(self):
        ctx = multiprocessing.get_context("spawn")
        queue = ctx.Queue()
        procs = [ctx.Process(target=mp_submit_worker, args=(str(self.tmp), queue)) for _ in range(8)]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(10)
            self.assertEqual(proc.exitcode, 0)
        submitted = [queue.get(timeout=2) for _ in procs]
        self.assertTrue(all(kind == "ok" for kind, _ in submitted), submitted)
        task_ids = {value for _, value in submitted}
        self.assertEqual(len(task_ids), 1)

        task_id = next(iter(task_ids))
        queue = ctx.Queue()
        procs = [ctx.Process(target=mp_claim_worker, args=(str(self.tmp), task_id, queue)) for _ in range(8)]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(10)
            self.assertEqual(proc.exitcode, 0)
        claimed = [queue.get(timeout=2) for _ in procs]
        self.assertEqual(sum(1 for kind, _ in claimed if kind == "ok"), 1)
        self.assertEqual(sum(1 for kind, value in claimed if kind == "err" and value == "stale_version"), 7)
        self.assertEqual(Spool(self.tmp)._load(task_id)["status"], "claimed")

    def test_restart_recovers_tasks_and_unnotified_alerts(self):
        s1 = Spool(self.tmp)
        task = submit(s1)
        s2 = Spool(self.tmp)
        events = []
        self.assertEqual(s2.check()["tasks"][0]["task_id"], task["task_id"])
        self.assertEqual(scan_and_notify(s2, lambda *_a, **_k: events.append(_k) or True)["pushed"], 1)
        self.assertTrue(read_json(self.tmp / "notifications.json"))

    def test_crash_window_duplicate_alert_is_harmless_and_claim_cas_still_single(self):
        s = Spool(self.tmp)
        task = submit(s)
        events = []
        scan_and_notify(s, lambda *a, **k: events.append(k["event_id"]) or True)
        (self.tmp / "notifications.json").unlink()
        scan_and_notify(Spool(self.tmp), lambda *a, **k: events.append(k["event_id"]) or True)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0], events[1])
        s.mutate_lingtai("claim", {"task_id": task["task_id"], "expected_version": 1})
        with self.assertRaisesRegex(BridgeError, "stale_version"):
            s.mutate_lingtai("claim", {"task_id": task["task_id"], "expected_version": 1})

    def test_malformed_and_tampered_state_fail_closed(self):
        s = Spool(self.tmp)
        task = submit(s)
        path = self.tmp / "tasks" / task["task_id"] / "state.json"
        original = path.read_bytes()
        path.write_text("{bad", encoding="utf-8")
        with self.assertRaisesRegex(BridgeError, "state_tampered"):
            s.get_status({"task_id": task["task_id"]})
        path.write_bytes(original)
        state = read_json(path)
        state["request"]["objective"] = "tampered"
        path.write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaisesRegex(BridgeError, "state_tampered"):
            s.get_status({"task_id": task["task_id"]})

    def test_whole_state_integrity_binds_result_evidence_progress_owner_and_timestamps(self):
        fields = [
            ("result", "FORGED_RESULT"),
            ("evidence", ["FORGED_EVIDENCE"]),
            ("public_progress", "FORGED_PROGRESS"),
            ("owner", "forged-owner"),
            ("updated_at", "2099-01-01T00:00:00+00:00"),
            ("created_at", "2099-01-01T00:00:00+00:00"),
        ]
        for field, value in fields:
            with self.subTest(field=field):
                local = self.tmp / field
                s = Spool(local)
                task = submit(s)
                claimed = s.mutate_lingtai("claim", {"task_id": task["task_id"], "expected_version": 1})
                running = s.mutate_lingtai("progress", {"task_id": task["task_id"], "expected_version": claimed["version"], "state": "running", "summary": "legit progress"})
                s.mutate_lingtai("complete", {"task_id": task["task_id"], "expected_version": running["version"], "result": "legit result", "evidence": ["legit evidence"]})
                path = local / "tasks" / task["task_id"] / "state.json"
                state = read_json(path)
                state[field] = value
                self.rawWriteState(path, state)
                with self.assertRaisesRegex(BridgeError, "state_tampered"):
                    s.get_result({"task_id": task["task_id"]})

    def test_symlink_path_and_task_id_attacks_fail_closed(self):
        s = Spool(self.tmp / "spool")
        with self.assertRaises(BridgeError):
            s.get_status({"task_id": "../escape"})
        bad = self.tmp / "spool" / "tasks" / "wb-11111111111111111111111111111111"
        bad.symlink_to(self.tmp)
        with self.assertRaises(BridgeError):
            s.get_status({"task_id": "wb-11111111111111111111111111111111"})

    def test_configured_spool_and_layout_symlinks_are_rejected(self):
        target = self.tmp / "target"
        target.mkdir()
        root_link = self.tmp / "root-link"
        root_link.symlink_to(target)
        with self.assertRaisesRegex(BridgeError, "spool_invalid"):
            Spool(root_link)
        for name in ["tasks", "idempotency", "locks"]:
            root = self.tmp / f"root-{name}"
            root.mkdir()
            layout_target = self.tmp / f"layout-target-{name}"
            layout_target.mkdir()
            (root / name).symlink_to(layout_target)
            with self.assertRaisesRegex(BridgeError, "spool_invalid"):
                Spool(root)

    def test_secret_input_refused_without_marker_in_spool_or_error(self):
        s = Spool(self.tmp)
        with self.assertRaises(BridgeError) as ctx:
            s.submit({"objective": "use api_key=SUPERSECRET123456789"})
        self.assertNotIn("SUPERSECRET", ctx.exception.message)
        serialized = b"".join(p.read_bytes() for p in self.tmp.rglob("*") if p.is_file())
        self.assertNotIn(b"SUPERSECRET", serialized)

    def test_licc_event_passes_exact_c46_validate_event_and_omits_proposal_text(self):
        from lingtai.services.mcp_inbox import validate_event

        s = Spool(self.tmp / "spool")
        task = s.submit({"objective": "PROPOSAL TEXT MUST NOT BE IN EVENT"})
        agent_dir = self.tmp / "agent"
        old_agent = os.environ.get("LINGTAI_AGENT_DIR")
        old_mcp = os.environ.get("LINGTAI_MCP_NAME")
        os.environ["LINGTAI_AGENT_DIR"] = str(agent_dir)
        os.environ["LINGTAI_MCP_NAME"] = "workbuddy_bridge"
        try:
            self.assertEqual(scan_and_notify(s)["pushed"], 1)
        finally:
            if old_agent is None:
                os.environ.pop("LINGTAI_AGENT_DIR", None)
            else:
                os.environ["LINGTAI_AGENT_DIR"] = old_agent
            if old_mcp is None:
                os.environ.pop("LINGTAI_MCP_NAME", None)
            else:
                os.environ["LINGTAI_MCP_NAME"] = old_mcp
        event_file = next((agent_dir / ".mcp_inbox" / "workbuddy_bridge").glob("*.json"))
        event = read_json(event_file)
        ok, err = validate_event(event)
        self.assertTrue(ok, err)
        blob = json.dumps(event, ensure_ascii=False)
        self.assertIn(task["task_id"], blob)
        self.assertIn(task["request_digest"], blob)
        self.assertNotIn("PROPOSAL TEXT", blob)

    def test_actual_stdio_mcp_smoke_for_both_roles(self):
        async def stdio_call(role: str, spool: Path, tool: str, args: dict):
            env = os.environ.copy()
            env["PYTHONPATH"] = str(PKG / "src") + os.pathsep + env.get("PYTHONPATH", "")
            params = StdioServerParameters(
                command=str(PY),
                args=["-m", "workbuddy_lingtai_bridge", "--role", role, "--spool", str(spool)],
                env=env,
                cwd=str(PKG),
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    result = await session.call_tool(tool, args)
                    return [t.name for t in tools.tools], parse_result(result)

        tools, submitted = asyncio.run(stdio_call("workbuddy", self.tmp, "submit_task", {"objective": "stdio synthetic"}))
        self.assertEqual(tools, ["submit_task", "get_task_status", "request_task_cancel", "get_task_result"])
        self.assertEqual(submitted["status"], "ok")
        env = {
            "action": "read",
            "input": {"task_id": submitted["task_id"], "expected_digest": submitted["request_digest"]},
            "reasoning": "synthetic smoke",
        }
        tools, read = asyncio.run(stdio_call("lingtai", self.tmp, "workbuddy_bridge", env))
        self.assertEqual(tools, ["workbuddy_bridge"])
        self.assertEqual(read["authority"], "external_proposal_not_authorization")

    def test_notification_cursor_scan_is_serialized_across_processes(self):
        s = Spool(self.tmp)
        submit(s)
        ctx = multiprocessing.get_context("spawn")
        queue = ctx.Queue()
        procs = [ctx.Process(target=mp_notify_worker, args=(str(self.tmp), queue)) for _ in range(2)]
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(10)
            self.assertEqual(proc.exitcode, 0)
        items = [queue.get(timeout=2) for _ in range(3)]
        pushed_ids = [item for item in items if isinstance(item, str)]
        scan_results = [item for item in items if isinstance(item, tuple) and item[0] == "scan"]
        self.assertEqual(len(scan_results), 2)
        self.assertEqual(len(pushed_ids), 1)

    def test_watcher_survives_bounded_content_free_scan_exception(self):
        calls = []
        second_scan = asyncio.Event()

        def scan(_spool):
            calls.append("scan")
            if len(calls) == 1:
                raise RuntimeError("PROPOSAL TEXT MUST NOT LEAK")
            second_scan.set()

        async def run_watch():
            task = asyncio.create_task(watch_notifications_forever(Spool(self.tmp), interval=0.01, scan=scan))
            await asyncio.wait_for(second_scan.wait(), timeout=1)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            asyncio.run(run_watch())
        self.assertGreaterEqual(len(calls), 2)
        stderr = err.getvalue()
        self.assertIn("bridge watcher scan failed; retrying", stderr)
        self.assertNotIn("PROPOSAL TEXT", stderr)

    def test_canonical_digest_is_deterministic_documented_demo(self):
        s = Spool(self.tmp)
        request = {
            "objective": "demo",
            "constraints": ["synthetic only"],
            "deliverables": ["inline result"],
            "stop_conditions": [],
        }
        task = s.submit({**request, "idempotency_key": "demo-key"})
        self.assertEqual(task["request_digest"], sha256_hex(canonical_bytes(request)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
