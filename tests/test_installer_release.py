from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import venv
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "install_macos.py"
RELEASE = ROOT / "scripts" / "build_release.py"
SENTINEL = "".join(("SYN", "THE", "TIC", "_", "LE", "AK", "_", "SEN", "TIN", "EL", "_", "VAL", "UE"))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def inventory(root: Path) -> dict[str, tuple[str, int, bytes | None]]:
    out = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        st_mode = mode(p)
        if p.is_symlink():
            out[rel] = ("symlink", st_mode, os.readlink(p).encode())
        elif p.is_dir():
            out[rel] = ("dir", st_mode, None)
        else:
            out[rel] = ("file", st_mode, p.read_bytes())
    return out


def write_json(path: Path, value: object, mode_value: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    if mode_value is not None:
        path.chmod(mode_value)


class InstallerReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.tmp = Path(self.td.name)
        self.agent = self.tmp / "agent"
        self.project = self.tmp / "workbuddy-project"
        self.wb_dir = self.project / ".workbuddy"
        self.wb_config = self.wb_dir / "mcp.json"
        self.agent.mkdir()
        self.project.mkdir()
        runtime = self.agent / "runtime" / "venv-test" / "bin"
        runtime.mkdir(parents=True)
        py = runtime / "python"
        py.write_text("#!/bin/sh\nexec python3 \"$@\"\n", encoding="utf-8")
        py.chmod(0o755)
        write_json(self.agent / "init.json", {"name": "synthetic", "mcp": {}}, 0o600)
        (self.agent / ".secrets").write_text(SENTINEL, encoding="utf-8")
        (self.agent / "mcp_registry.jsonl").write_text(json.dumps({"name": "other", "summary": "existing", "transport": "stdio", "command": str(py), "args": [], "env": {}, "source": "local-agent-package"}) + "\n", encoding="utf-8")
        (self.agent / "mcp_registry.jsonl").chmod(0o640)
        write_json(self.wb_config, {"mcpServers": {"other": {"command": str(py), "args": []}}}, 0o600)

    def tearDown(self) -> None:
        self.td.cleanup()

    def run_installer(self, *args: str, ok: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        proc_env = os.environ.copy()
        if env:
            proc_env.update(env)
        cp = subprocess.run([sys.executable, str(INSTALLER), *args], cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, env=proc_env)
        if ok and cp.returncode != 0:
            self.fail(cp.stderr)
        if not ok and cp.returncode == 0:
            self.fail(cp.stdout)
        return cp

    def test_default_plan_is_byte_mode_inventory_identical(self):
        before = inventory(self.tmp)
        cp = self.run_installer("--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        self.assertEqual(inventory(self.tmp), before)
        plan = json.loads(cp.stdout)
        self.assertFalse(plan["mutates"])
        self.assertEqual(plan["registry_record"]["transport"], "stdio")
        self.assertEqual(plan["init_entry"]["type"], "stdio")
        self.assertNotIn("transport", plan["init_entry"])

    def test_apply_writes_expected_entries_receipt_and_second_apply_refuses(self):
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        self.assertTrue(receipt.exists())
        data = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(mode(self.agent / "init.json"), 0o600)
        self.assertEqual(mode(self.agent / "mcp_registry.jsonl"), 0o640)
        self.assertEqual(mode(self.agent / "workbuddy_bridge"), 0o700)
        self.assertTrue(self.wb_config.exists())
        self.assertEqual(data["generated"]["registry"]["transport"], "stdio")
        self.assertEqual(data["generated"]["init"]["type"], "stdio")
        self.assertEqual(data["generated"]["registry"]["args"][2:4], ["--role", "lingtai"])
        self.assertEqual(data["generated"]["workbuddy"]["args"][2:4], ["--role", "workbuddy"])
        self.assertTrue(Path(data["generated"]["registry"]["command"]).is_absolute())
        self.assertTrue(Path(data["generated"]["registry"]["args"][-1]).is_absolute())
        before = inventory(self.tmp)
        self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project), ok=False)
        self.assertEqual(inventory(self.tmp), before)

    def test_name_collision_symlink_and_malformed_configs_refuse_without_mutation(self):
        init = json.loads((self.agent / "init.json").read_text(encoding="utf-8"))
        init["mcp"]["workbuddy_bridge"] = {}
        (self.agent / "init.json").write_text(json.dumps(init), encoding="utf-8")
        before = inventory(self.tmp)
        self.run_installer("--agent-dir", str(self.agent), "--workbuddy-project", str(self.project), ok=False)
        self.assertEqual(inventory(self.tmp), before)
        init["mcp"].pop("workbuddy_bridge")
        (self.agent / "init.json").write_text(json.dumps(init), encoding="utf-8")
        self.wb_config.write_text("{bad", encoding="utf-8")
        before = inventory(self.tmp)
        self.run_installer("--agent-dir", str(self.agent), "--workbuddy-project", str(self.project), ok=False)
        self.assertEqual(inventory(self.tmp), before)
        self.wb_config.unlink()
        self.wb_config.symlink_to(self.agent / "init.json")
        before = inventory(self.tmp)
        self.run_installer("--agent-dir", str(self.agent), "--workbuddy-project", str(self.project), ok=False)
        self.assertEqual(inventory(self.tmp), before)

    def test_rollback_restores_bytes_modes_and_refuses_after_drift(self):
        init_before = (self.agent / "init.json").read_bytes()
        registry_before = (self.agent / "mcp_registry.jsonl").read_bytes()
        wb_before = self.wb_config.read_bytes()
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        self.run_installer("rollback", "--receipt", str(receipt))
        self.assertEqual((self.agent / "init.json").read_bytes(), init_before)
        self.assertEqual((self.agent / "mcp_registry.jsonl").read_bytes(), registry_before)
        self.assertEqual(self.wb_config.read_bytes(), wb_before)
        self.assertEqual(mode(self.agent / "init.json"), 0o600)
        self.assertEqual(mode(self.agent / "mcp_registry.jsonl"), 0o640)
        self.assertFalse((self.agent / "workbuddy_bridge").exists())
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        self.wb_config.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        self.run_installer("rollback", "--receipt", str(receipt), ok=False)

    def test_apply_creates_and_rolls_back_new_workbuddy_dir_only_when_absent(self):
        shutil.rmtree(self.wb_dir)
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        self.assertEqual(mode(self.wb_dir), 0o700)
        self.assertTrue(self.wb_config.exists())
        self.run_installer("rollback", "--receipt", str(receipt))
        self.assertFalse(self.wb_dir.exists())
        self.assertFalse((self.agent / "workbuddy_bridge").exists())
        self.assertTrue((self.agent / "workbuddy_bridge.rollback-quarantine").exists())

    def test_rollback_preserves_preexisting_empty_workbuddy_dir_mode_and_inventory(self):
        self.wb_config.unlink()
        self.wb_dir.chmod(0o711)
        before = inventory(self.tmp)
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        data = json.loads(receipt.read_text(encoding="utf-8"))
        self.assertEqual(data["before"]["workbuddy_dir"], {"path": str(self.wb_dir.resolve()), "exists": True, "mode": "0711", "created_by_installer": False})
        self.run_installer("rollback", "--receipt", str(receipt))
        after = inventory(self.tmp)
        after.pop("agent/workbuddy_bridge.rollback-quarantine", None)
        after = {k: v for k, v in after.items() if not k.startswith("agent/workbuddy_bridge.rollback-quarantine/")}
        self.assertEqual(after, before)

    def test_real_shape_venv_path_with_symlinked_python_is_accepted(self):
        real_python = self.agent / "runtime" / "real-python"
        real_python.write_text("#!/bin/sh\nexec python3 \"$@\"\n", encoding="utf-8")
        real_python.chmod(0o755)
        venv = self.agent / "runtime" / "venv-real"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").symlink_to(real_python)
        write_json(self.agent / "init.json", {"name": "synthetic", "mcp": {}, "venv_path": str(venv)}, 0o600)
        cp = self.run_installer("--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        plan = json.loads(cp.stdout)
        self.assertEqual(plan["registry_record"]["command"], str(venv / "bin" / "python"))

    def test_stdlib_venv_path_returns_alias_and_preserves_sys_prefix(self):
        venv_dir = self.tmp / "stdlib-venv"
        venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
        write_json(self.agent / "init.json", {"name": "synthetic", "mcp": {}, "venv_path": str(venv_dir)}, 0o600)
        cp = self.run_installer("--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        command = Path(json.loads(cp.stdout)["registry_record"]["command"])
        self.assertEqual(command, venv_dir / "bin" / "python")
        prefix = subprocess.check_output([str(command), "-c", "import sys; print(sys.prefix)"], text=True).strip()
        self.assertEqual(Path(prefix).resolve(), venv_dir.resolve())

    def test_root_nested_and_owned_root_symlinks_refuse_without_mutation(self):
        for target, link_name, args in [
            (self.agent, "agent-link", lambda p: ("--agent-dir", str(p), "--workbuddy-project", str(self.project))),
            (self.project, "project-link", lambda p: ("--agent-dir", str(self.agent), "--workbuddy-project", str(p))),
        ]:
            link = self.tmp / link_name
            link.symlink_to(target)
            before = inventory(self.tmp)
            self.run_installer(*args(link), ok=False)
            self.assertEqual(inventory(self.tmp), before)
        self.wb_config.unlink()
        self.wb_dir.rmdir()
        self.wb_dir.symlink_to(self.tmp)
        before = inventory(self.tmp)
        self.run_installer("--agent-dir", str(self.agent), "--workbuddy-project", str(self.project), ok=False)
        self.assertEqual(inventory(self.tmp), before)
        self.wb_dir.unlink()
        self.wb_dir.mkdir()
        (self.agent / "workbuddy_bridge").symlink_to(self.tmp)
        before = inventory(self.tmp)
        self.run_installer("--agent-dir", str(self.agent), "--workbuddy-project", str(self.project), ok=False)
        self.assertEqual(inventory(self.tmp), before)

    def test_injected_post_workbuddy_write_failure_restores_exact_inventory(self):
        shutil.rmtree(self.wb_dir)
        before = inventory(self.tmp)
        self.run_installer(
            "apply",
            "--agent-dir",
            str(self.agent),
            "--workbuddy-project",
            str(self.project),
            ok=False,
            env={"WORKBUDDY_LINGTAI_BRIDGE_INJECT_FAIL_AFTER_WORKBUDDY_WRITE": "1"},
        )
        self.assertEqual(inventory(self.tmp), before)

    def test_apply_setup_and_backup_failures_restore_inventory_and_allow_retry(self):
        for stage in ["after_backup_dir_mkdir", "after_backup_dir_chmod", "after_init_backup", "after_registry_backup", "after_workbuddy_backup"]:
            with self.subTest(stage=stage):
                self.tearDown()
                self.setUp()
                before = inventory(self.tmp)
                failed = self.run_installer(
                    "apply",
                    "--agent-dir",
                    str(self.agent),
                    "--workbuddy-project",
                    str(self.project),
                    ok=False,
                    env={"WORKBUDDY_LINGTAI_BRIDGE_INJECT_FAIL_STAGE": stage},
                )
                self.assertNotIn("Traceback", failed.stderr)
                self.assertEqual(inventory(self.tmp), before)
                self.assertFalse((self.agent / "workbuddy_bridge").exists())
                cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
                self.assertTrue(Path(json.loads(cp.stdout)["receipt"]).exists())

    def test_strict_rollback_rejects_forged_and_tampered_receipts_without_victim_change(self):
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        data = json.loads(receipt.read_text(encoding="utf-8"))
        victim = self.tmp / "victim.txt"
        victim.write_text("ORIGINAL", encoding="utf-8")
        forged_backup = self.tmp / "replacement.txt"
        forged_backup.write_text("REPLACED", encoding="utf-8")
        data["before"]["init"]["path"] = str(victim)
        data["before"]["init"]["backup"] = str(forged_backup)
        data["before"]["init"]["sha256"] = sha(forged_backup)
        data["after"]["init"]["path"] = str(victim)
        data["after"]["init"]["sha256"] = sha(victim)
        receipt.write_text(json.dumps(data), encoding="utf-8")
        self.run_installer("rollback", "--receipt", str(receipt), ok=False)
        self.assertEqual(victim.read_text(encoding="utf-8"), "ORIGINAL")

        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project), ok=False)
        self.assertNotEqual(cp.returncode, 0)

    def test_receipt_extra_key_backup_drift_and_receipt_symlink_refuse(self):
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        original = receipt.read_text(encoding="utf-8")
        data = json.loads(original)
        data["extra"] = True
        receipt.write_text(json.dumps(data), encoding="utf-8")
        self.run_installer("rollback", "--receipt", str(receipt), ok=False)
        receipt.write_text(original, encoding="utf-8")
        backup = Path(json.loads(original)["before"]["init"]["backup"])
        backup.write_text("backup drift", encoding="utf-8")
        self.run_installer("rollback", "--receipt", str(receipt), ok=False)
        backup.write_bytes(json.loads(original)["before"]["init"]["sha256"].encode())
        link = self.tmp / "receipt-link.json"
        link.symlink_to(receipt)
        self.run_installer("rollback", "--receipt", str(link), ok=False)

    def test_rollback_quarantine_collision_refuses_without_mutation(self):
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        quarantine = self.agent / "workbuddy_bridge.rollback-quarantine"
        quarantine.mkdir()
        before = inventory(self.tmp)
        self.run_installer("rollback", "--receipt", str(receipt), ok=False)
        self.assertEqual(inventory(self.tmp), before)

    def test_rollback_broken_quarantine_symlink_refuses_without_traceback_or_mutation(self):
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        quarantine = self.agent / "workbuddy_bridge.rollback-quarantine"
        quarantine.symlink_to(self.agent / "missing-quarantine-target")
        before = inventory(self.tmp)
        failed = self.run_installer("rollback", "--receipt", str(receipt), ok=False)
        self.assertNotIn("Traceback", failed.stderr)
        self.assertEqual(inventory(self.tmp), before)

    def test_rollback_refuses_symlinked_owned_root_without_mutation(self):
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        owned = self.agent / "workbuddy_bridge"
        moved = self.agent / "moved-owned-root"
        owned.rename(moved)
        owned.symlink_to(moved)
        before = inventory(self.tmp)
        self.run_installer("rollback", "--receipt", str(receipt), ok=False)
        self.assertEqual(inventory(self.tmp), before)

    def test_no_secret_marker_in_installer_outputs_receipt_or_generated_files(self):
        cp = self.run_installer("apply", "--agent-dir", str(self.agent), "--workbuddy-project", str(self.project))
        receipt = Path(json.loads(cp.stdout)["receipt"])
        blob = cp.stdout + cp.stderr + receipt.read_text(encoding="utf-8")
        for p in (self.agent / "workbuddy_bridge").rglob("*"):
            if p.is_file():
                blob += p.read_text(encoding="utf-8", errors="ignore")
        self.assertNotIn(SENTINEL, blob)

    def test_release_zip_is_deterministic_and_contains_only_public_files(self):
        cp1 = subprocess.run([sys.executable, str(RELEASE), "--check-deterministic"], cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(cp1.returncode, 0, cp1.stderr)
        first = json.loads(cp1.stdout)
        cp2 = subprocess.run([sys.executable, str(RELEASE), "--check-deterministic"], cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(cp2.returncode, 0, cp2.stderr)
        second = json.loads(cp2.stdout)
        self.assertEqual(first["sha256"], second["sha256"])
        archive = ROOT / "dist" / first["archive"]
        with zipfile.ZipFile(archive) as zf:
            names = zf.namelist()
            marker = SENTINEL.encode("utf-8")
            for name in names:
                self.assertNotIn(marker, zf.read(name), name)
        self.assertTrue(all(name.startswith("workbuddy-lingtai-bridge-0.1.0/") for name in names))
        forbidden = ("__pycache__", ".pyc", ".pytest_cache", ".git", "dist/")
        self.assertFalse(any(any(part in name for part in forbidden) for name in names))

    def test_release_builder_ignores_git_metadata_without_archiving_it(self):
        git_dir = ROOT / ".git"
        config = git_dir / "config"
        git_dir.mkdir(exist_ok=True)
        config.write_text("[core]\nrepositoryformatversion = 0\n", encoding="utf-8")
        try:
            cp = subprocess.run([sys.executable, str(RELEASE), "--check-deterministic"], cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            self.assertEqual(cp.returncode, 0, cp.stderr)
            archive = ROOT / "dist" / json.loads(cp.stdout)["archive"]
            with zipfile.ZipFile(archive) as zf:
                self.assertFalse(any("/.git/" in name or name.endswith("/.git/config") for name in zf.namelist()))
        finally:
            shutil.rmtree(git_dir, ignore_errors=True)

    def test_release_builder_rejects_unexpected_public_file_and_file_symlink(self):
        env_file = ROOT / ".env"
        env_file.write_text("SHOULD_NOT_SHIP=1\n", encoding="utf-8")
        try:
            cp = subprocess.run([sys.executable, str(RELEASE)], cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("unexpected file", cp.stderr + cp.stdout)
        finally:
            env_file.unlink(missing_ok=True)
        link = ROOT / "leak.txt"
        link.symlink_to(ROOT / "README.md")
        try:
            cp = subprocess.run([sys.executable, str(RELEASE)], cwd=ROOT, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            self.assertNotEqual(cp.returncode, 0)
            self.assertIn("symlink", cp.stderr + cp.stdout)
        finally:
            link.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
