#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

BRIDGE_NAME = "workbuddy_bridge"
WORKBUDDY_NAME = "workbuddy-lingtai-bridge"
PACKAGE_DIRNAME = "workbuddy_bridge"
RECEIPT_NAME = "install-receipt.json"
PRIVATE_MODE = 0o700


class InstallError(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def reject_symlink(path: Path, label: str, *, must_exist: bool = True) -> None:
    if path.is_symlink():
        raise InstallError(f"{label} must not be a symlink")
    if must_exist and not path.exists():
        raise InstallError(f"{label} is missing")


def require_executable(path: Path, label: str) -> Path:
    if not path.exists():
        raise InstallError(f"{label} is missing")
    resolved = path.resolve(strict=True)
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise InstallError(f"{label} must resolve to an executable file")
    return Path(os.path.abspath(path))


def read_json(path: Path, label: str) -> Any:
    reject_symlink(path, label)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        raise InstallError(f"{label} is not valid JSON: {type(e).__name__}") from None


def write_json_atomic(path: Path, value: Any, file_mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, sort_keys=True, indent=2)
            f.write("\n")
        os.chmod(tmp, file_mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def append_jsonl_atomic(path: Path, records: list[dict[str, Any]], file_mode: int) -> None:
    data = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for r in records)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.chmod(tmp, file_mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def load_registry(path: Path) -> list[dict[str, Any]]:
    reject_symlink(path, "registry")
    records: list[dict[str, Any]] = []
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except Exception:
            raise InstallError(f"registry line {idx} is not valid JSON")
        if not isinstance(record, dict):
            raise InstallError(f"registry line {idx} is not an object")
        records.append(record)
    return records


def derive_runtime(agent_dir: Path, init: dict[str, Any]) -> Path:
    for key in ("runtime_python", "python"):
        value = init.get(key)
        if isinstance(value, str) and value:
            p = Path(value).expanduser()
            if not p.is_absolute():
                p = agent_dir / p
            return require_executable(p, f"init.json {key}")
    venv_path = init.get("venv_path")
    if isinstance(venv_path, str) and venv_path:
        venv = Path(venv_path).expanduser()
        if not venv.is_absolute():
            venv = agent_dir / venv
        reject_symlink(venv, "init.json venv_path")
        return require_executable(venv / "bin" / "python", "target venv Python")
    runtime = agent_dir / "runtime"
    candidates = sorted(runtime.glob("venv-*/bin/python")) + [runtime / "bin" / "python"]
    for p in candidates:
        if p.exists():
            return require_executable(p, "target runtime Python")
    raise InstallError("target runtime Python is missing")


def file_record(path: Path) -> dict[str, Any]:
    return {"path": str(path), "sha256": sha256_file(path), "mode": f"{mode(path):04o}", "exists": True}


def backup_file(path: Path, backup_dir: Path) -> dict[str, Any]:
    rec = file_record(path)
    dst = backup_dir / path.name
    shutil.copy2(path, dst, follow_symlinks=False)
    os.chmod(dst, mode(path))
    rec["backup"] = str(dst)
    return rec


def workbuddy_dir_record(path: Path) -> dict[str, Any]:
    if path.exists():
        return {"path": str(path), "exists": True, "mode": f"{mode(path):04o}", "created_by_installer": False}
    return {"path": str(path), "exists": False, "mode": None, "created_by_installer": True}


def inject_failure(stage: str) -> None:
    if os.environ.get("WORKBUDDY_LINGTAI_BRIDGE_INJECT_FAIL_STAGE") == stage:
        raise InstallError(f"injected failure at {stage}")


def copy_package(repo: Path, package_root: Path) -> None:
    srcs = [repo / "src", repo / "pyproject.toml", repo / "README.md", repo / "LICENSE"]
    package_root.mkdir(parents=True, exist_ok=False)
    os.chmod(package_root, PRIVATE_MODE)
    for src in srcs:
        dst = package_root / src.name
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=False)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
    for p in package_root.rglob("*"):
        if p.is_symlink():
            raise InstallError("package copy contains a symlink")
        if p.is_dir():
            os.chmod(p, PRIVATE_MODE)


def entries(runtime_python: Path, package_src: Path, spool: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    env = {"PYTHONPATH": str(package_src)}
    base_args = ["-m", "workbuddy_lingtai_bridge"]
    registry = {
        "name": BRIDGE_NAME,
        "summary": "Local proposal-only WorkBuddy to LingTai bridge with fixed spool and LICC attention hook.",
        "transport": "stdio",
        "command": str(runtime_python),
        "args": base_args + ["--role", "lingtai", "--spool", str(spool)],
        "env": env,
        "source": "local-agent-package",
    }
    init_entry = {k: registry[k] for k in ("command", "args", "env")}
    init_entry["type"] = "stdio"
    workbuddy = {
        "command": str(runtime_python),
        "args": base_args + ["--role", "workbuddy", "--spool", str(spool)],
        "env": env,
    }
    return registry, init_entry, workbuddy


def validate_registry_record(record: dict[str, Any]) -> None:
    try:
        from lingtai.services.mcp_registry import validate_record
    except Exception:
        validate_record = None
    if validate_record is not None:
        ok, err = validate_record(record)
        if not ok:
            raise InstallError(f"generated registry record failed LingTai validation: {err}")
    required = {"name", "summary", "transport", "command", "args", "env", "source"}
    if set(record) != required or record["transport"] != "stdio" or record["name"] != BRIDGE_NAME:
        raise InstallError("generated registry record shape is invalid")


def preflight(agent_dir: Path, workbuddy_project: Path) -> dict[str, Any]:
    supplied_agent = agent_dir.expanduser()
    supplied_project = workbuddy_project.expanduser()
    reject_symlink(supplied_agent, "agent directory")
    reject_symlink(supplied_project, "WorkBuddy project directory")
    agent_dir = supplied_agent.resolve(strict=False)
    workbuddy_project = supplied_project.resolve(strict=False)
    reject_symlink(agent_dir, "agent directory")
    reject_symlink(workbuddy_project, "WorkBuddy project directory")
    init_path = agent_dir / "init.json"
    registry_path = agent_dir / "mcp_registry.jsonl"
    reject_symlink(init_path, "init.json")
    reject_symlink(registry_path, "registry")
    init = read_json(init_path, "init.json")
    if not isinstance(init, dict):
        raise InstallError("init.json root is not an object")
    registry = load_registry(registry_path)
    runtime_python = derive_runtime(agent_dir, init)
    wb_dir = workbuddy_project / ".workbuddy"
    reject_symlink(wb_dir, "WorkBuddy config directory", must_exist=False)
    wb_config = wb_dir / "mcp.json"
    reject_symlink(wb_config, "WorkBuddy config", must_exist=False)
    wb = read_json(wb_config, "WorkBuddy config") if wb_config.exists() else {"mcpServers": {}}
    if not isinstance(wb, dict):
        raise InstallError("WorkBuddy config root is not an object")
    init_mcp = init.get("mcp", {})
    if init_mcp is None:
        init_mcp = {}
    if not isinstance(init_mcp, dict):
        raise InstallError("init.json mcp is not an object")
    wb_servers = wb.get("mcpServers", {})
    if wb_servers is None:
        wb_servers = {}
    if not isinstance(wb_servers, dict):
        raise InstallError("WorkBuddy mcpServers is not an object")
    existing_reg = [r for r in registry if r.get("name") == BRIDGE_NAME]
    if existing_reg or BRIDGE_NAME in init_mcp or WORKBUDDY_NAME in wb_servers:
        raise InstallError("bridge name collision or previous install exists")
    owned_root = agent_dir / PACKAGE_DIRNAME
    reject_symlink(owned_root, "bridge install root", must_exist=False)
    if owned_root.exists():
        raise InstallError("bridge install root already exists")
    return {
        "agent_dir": agent_dir,
        "workbuddy_project": workbuddy_project,
        "workbuddy_dir": wb_dir,
        "init_path": init_path,
        "registry_path": registry_path,
        "workbuddy_config": wb_config,
        "init": init,
        "registry": registry,
        "workbuddy": wb,
        "runtime_python": runtime_python,
        "owned_root": owned_root,
    }


def plan(args: argparse.Namespace) -> int:
    info = preflight(Path(args.agent_dir), Path(args.workbuddy_project))
    package_src = info["owned_root"] / "package" / "src"
    spool = info["owned_root"] / "spool"
    registry, init_entry, workbuddy = entries(info["runtime_python"], package_src, spool)
    validate_registry_record(registry)
    print(json.dumps({
        "status": "plan",
        "mutates": False,
        "agent_dir": str(info["agent_dir"]),
        "workbuddy_project": str(info["workbuddy_project"]),
        "registry_record": registry,
        "init_entry": init_entry,
        "workbuddy_entry": workbuddy,
        "refresh_step": "After apply, run /refresh in the target LingTai agent.",
        "workbuddy_health_step": "In WorkBuddy, verify the project MCP server is healthy, then run a smoke proposal.",
    }, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


def apply(args: argparse.Namespace) -> int:
    repo = Path(__file__).resolve().parents[1]
    info = preflight(Path(args.agent_dir), Path(args.workbuddy_project))
    owned = info["owned_root"]
    package_root = owned / "package"
    spool = owned / "spool"
    backups = owned / "backups"
    backup_dir = backups / "initial"
    workbuddy_dir_existed = info["workbuddy_dir"].exists()
    registry_record, init_entry, workbuddy_entry = entries(info["runtime_python"], package_root / "src", spool)
    validate_registry_record(registry_record)
    before: dict[str, Any] = {
        "workbuddy_dir": workbuddy_dir_record(info["workbuddy_dir"]),
    }
    try:
        backup_dir.mkdir(parents=True, exist_ok=False)
        inject_failure("after_backup_dir_mkdir")
        os.chmod(owned, PRIVATE_MODE)
        os.chmod(backups, PRIVATE_MODE)
        os.chmod(backup_dir, PRIVATE_MODE)
        inject_failure("after_backup_dir_chmod")
        before["init"] = backup_file(info["init_path"], backup_dir)
        inject_failure("after_init_backup")
        before["registry"] = backup_file(info["registry_path"], backup_dir)
        inject_failure("after_registry_backup")
        before["workbuddy_config"] = backup_file(info["workbuddy_config"], backup_dir) if info["workbuddy_config"].exists() else {"path": str(info["workbuddy_config"]), "exists": False}
        inject_failure("after_workbuddy_backup")
        copy_package(repo, package_root)
        spool.mkdir(parents=True, exist_ok=False)
        os.chmod(spool, PRIVATE_MODE)
        init = dict(info["init"])
        init["mcp"] = dict(init.get("mcp") or {})
        init["mcp"][BRIDGE_NAME] = init_entry
        registry = [*info["registry"], registry_record]
        wb = dict(info["workbuddy"])
        wb["mcpServers"] = dict(wb.get("mcpServers") or {})
        wb["mcpServers"][WORKBUDDY_NAME] = workbuddy_entry
        write_json_atomic(info["init_path"], init, int(before["init"]["mode"], 8))
        append_jsonl_atomic(info["registry_path"], registry, int(before["registry"]["mode"], 8))
        wb_mode = int(before["workbuddy_config"]["mode"], 8) if before["workbuddy_config"].get("exists") else 0o600
        if not info["workbuddy_dir"].exists():
            info["workbuddy_dir"].mkdir(mode=PRIVATE_MODE)
        write_json_atomic(info["workbuddy_config"], wb, wb_mode)
        if os.environ.get("WORKBUDDY_LINGTAI_BRIDGE_INJECT_FAIL_AFTER_WORKBUDDY_WRITE") == "1":
            raise InstallError("injected failure after WorkBuddy config write")
        after = {
            "init": file_record(info["init_path"]),
            "registry": file_record(info["registry_path"]),
            "workbuddy_config": file_record(info["workbuddy_config"]),
        }
        receipt = {
            "schema_version": 1,
            "bridge": WORKBUDDY_NAME,
            "agent_dir": str(info["agent_dir"]),
            "workbuddy_project": str(info["workbuddy_project"]),
            "owned_root": str(owned),
            "package_root": str(package_root),
            "spool": str(spool),
            "before": before,
            "after": after,
            "generated": {"registry": registry_record, "init": init_entry, "workbuddy": workbuddy_entry},
            "rollback": "Run scripts/install_macos.py rollback --receipt <receipt path>",
        }
        write_json_atomic(owned / RECEIPT_NAME, receipt, 0o600)
    except Exception:
        for name, rec in before.items():
            if name == "workbuddy_dir":
                continue
            if rec.get("exists") and "backup" in rec:
                dst = Path(rec["path"])
                shutil.copy2(rec["backup"], dst, follow_symlinks=False)
                os.chmod(dst, int(rec["mode"], 8))
            elif not rec.get("exists"):
                dst = Path(rec["path"])
                if dst.exists() and not dst.is_symlink():
                    dst.unlink()
        if not workbuddy_dir_existed and info["workbuddy_dir"].exists() and not info["workbuddy_dir"].is_symlink():
            try:
                info["workbuddy_dir"].rmdir()
            except OSError:
                pass
        if owned.exists() and not owned.is_symlink():
            shutil.rmtree(owned)
        raise
    print(json.dumps({
        "status": "installed",
        "receipt": str(owned / RECEIPT_NAME),
        "refresh_step": "Run /refresh in the target LingTai agent.",
        "workbuddy_health_step": "Open WorkBuddy MCP settings for this project and verify workbuddy-lingtai-bridge is healthy.",
    }, sort_keys=True, indent=2))
    return 0


def _expect_keys(obj: Any, keys: set[str], label: str) -> None:
    if not isinstance(obj, dict) or set(obj) != keys:
        raise InstallError(f"{label} has invalid keys")


def _same_path(actual: str, expected: Path, label: str) -> None:
    if Path(actual).expanduser().resolve(strict=False) != expected.resolve(strict=False):
        raise InstallError(f"{label} path mismatch")


def _same_lexical_path(actual: str | Path, expected: Path, label: str) -> None:
    if Path(os.path.abspath(Path(actual).expanduser())) != Path(os.path.abspath(expected.expanduser())):
        raise InstallError(f"{label} lexical path mismatch")


def _validate_mode_string(value: Any, label: str) -> None:
    if not isinstance(value, str) or len(value) != 4 or any(ch not in "01234567" for ch in value):
        raise InstallError(f"{label} mode is invalid")


def _validate_existing_record(rec: Any, path: Path, backup_dir: Path, backup_name: str, label: str) -> None:
    _expect_keys(rec, {"path", "sha256", "mode", "exists", "backup"}, label)
    if rec["exists"] is not True:
        raise InstallError(f"{label} exists flag is invalid")
    _same_path(rec["path"], path, label)
    if not isinstance(rec["sha256"], str) or len(rec["sha256"]) != 64:
        raise InstallError(f"{label} sha256 is invalid")
    _validate_mode_string(rec["mode"], label)
    backup = Path(rec["backup"]).expanduser()
    reject_symlink(backup, f"{label} backup")
    expected_backup = backup_dir / backup_name
    _same_path(str(backup), expected_backup, f"{label} backup")
    if sha256_file(backup.resolve(strict=True)) != rec["sha256"] or f"{mode(backup):04o}" != rec["mode"]:
        raise InstallError(f"{label} backup drift; refusing rollback")


def _validate_optional_before_record(rec: Any, path: Path, backup_dir: Path, backup_name: str, label: str) -> None:
    if isinstance(rec, dict) and rec.get("exists") is False:
        _expect_keys(rec, {"path", "exists"}, label)
        _same_path(rec["path"], path, label)
        return
    _validate_existing_record(rec, path, backup_dir, backup_name, label)


def _validate_workbuddy_dir_record(rec: Any, path: Path) -> None:
    _expect_keys(rec, {"path", "exists", "mode", "created_by_installer"}, "before.workbuddy_dir")
    _same_path(rec["path"], path, "before.workbuddy_dir")
    if rec["exists"] is True:
        if rec["created_by_installer"] is not False:
            raise InstallError("before.workbuddy_dir provenance is invalid")
        _validate_mode_string(rec["mode"], "before.workbuddy_dir")
    elif rec["exists"] is False:
        if rec["created_by_installer"] is not True or rec["mode"] is not None:
            raise InstallError("before.workbuddy_dir provenance is invalid")
    else:
        raise InstallError("before.workbuddy_dir exists flag is invalid")


def _validate_after_record(rec: Any, path: Path, label: str) -> None:
    _expect_keys(rec, {"path", "sha256", "mode", "exists"}, label)
    if rec["exists"] is not True:
        raise InstallError(f"{label} exists flag is invalid")
    _same_path(rec["path"], path, label)
    if not isinstance(rec["sha256"], str) or len(rec["sha256"]) != 64:
        raise InstallError(f"{label} sha256 is invalid")
    _validate_mode_string(rec["mode"], label)


def validate_receipt(receipt_path: Path, receipt: Any) -> dict[str, Path]:
    _expect_keys(receipt, {"schema_version", "bridge", "agent_dir", "workbuddy_project", "owned_root", "package_root", "spool", "before", "after", "generated", "rollback"}, "receipt")
    if receipt["schema_version"] != 1 or receipt["bridge"] != WORKBUDDY_NAME:
        raise InstallError("receipt is not for this bridge")
    agent_lex = Path(receipt["agent_dir"]).expanduser()
    project_lex = Path(receipt["workbuddy_project"]).expanduser()
    owned_lex = Path(receipt["owned_root"]).expanduser()
    package_lex = Path(receipt["package_root"]).expanduser()
    spool_lex = Path(receipt["spool"]).expanduser()
    backup_dir_lex = owned_lex / "backups" / "initial"
    receipt_expected_lex = owned_lex / RECEIPT_NAME
    if receipt_path.parent != Path(os.path.abspath(owned_lex)):
        raise InstallError("receipt lexical parent is not the owned install root")
    _same_lexical_path(receipt_path, receipt_expected_lex, "receipt")
    for path, label in [
        (agent_lex, "agent directory"),
        (project_lex, "WorkBuddy project directory"),
        (owned_lex, "owned root"),
        (package_lex, "package root"),
        (spool_lex, "spool"),
        (backup_dir_lex, "backup directory"),
        (receipt_path, "receipt"),
    ]:
        reject_symlink(path, label)
    if Path(os.path.abspath(package_lex)) != Path(os.path.abspath(owned_lex / "package")) or Path(os.path.abspath(spool_lex)) != Path(os.path.abspath(owned_lex / "spool")):
        raise InstallError("owned child lexical path mismatch")
    agent_dir = agent_lex.resolve(strict=False)
    project = project_lex.resolve(strict=False)
    owned = owned_lex.resolve(strict=False)
    package_root = package_lex.resolve(strict=False)
    spool = spool_lex.resolve(strict=False)
    backup_dir = backup_dir_lex.resolve(strict=False)
    receipt_expected = owned / RECEIPT_NAME
    if receipt_path.resolve(strict=False) != receipt_expected.resolve(strict=False):
        raise InstallError("receipt path is not bound to owned install root")
    for path, label in [
        (agent_dir, "agent directory"),
        (project, "WorkBuddy project directory"),
        (owned, "owned root"),
        (backup_dir, "backup directory"),
        (receipt_path, "receipt"),
        (package_root, "package root"),
        (spool, "spool"),
    ]:
        reject_symlink(path, label)
    if package_root != owned / "package" or spool != owned / "spool":
        raise InstallError("owned child path mismatch")
    init_path = agent_dir / "init.json"
    registry_path = agent_dir / "mcp_registry.jsonl"
    wb_dir = project / ".workbuddy"
    wb_config = wb_dir / "mcp.json"
    for path, label in [(init_path, "init.json"), (registry_path, "registry"), (wb_dir, "WorkBuddy config directory"), (wb_config, "WorkBuddy config")]:
        reject_symlink(path, label)
    before = receipt["before"]
    after = receipt["after"]
    _expect_keys(before, {"init", "registry", "workbuddy_config", "workbuddy_dir"}, "before")
    _expect_keys(after, {"init", "registry", "workbuddy_config"}, "after")
    _validate_workbuddy_dir_record(before["workbuddy_dir"], wb_dir)
    _validate_existing_record(before["init"], init_path, backup_dir, "init.json", "before.init")
    _validate_existing_record(before["registry"], registry_path, backup_dir, "mcp_registry.jsonl", "before.registry")
    _validate_optional_before_record(before["workbuddy_config"], wb_config, backup_dir, "mcp.json", "before.workbuddy_config")
    _validate_after_record(after["init"], init_path, "after.init")
    _validate_after_record(after["registry"], registry_path, "after.registry")
    _validate_after_record(after["workbuddy_config"], wb_config, "after.workbuddy_config")
    _expect_keys(receipt["generated"], {"registry", "init", "workbuddy"}, "generated")
    return {
        "owned": owned,
        "backup_dir": backup_dir,
        "init": init_path,
        "registry": registry_path,
        "workbuddy_config": wb_config,
        "workbuddy_dir": wb_dir,
    }


def rollback(args: argparse.Namespace) -> int:
    supplied_receipt = Path(args.receipt).expanduser()
    reject_symlink(supplied_receipt, "receipt")
    receipt_path = Path(os.path.abspath(supplied_receipt))
    receipt = read_json(receipt_path, "receipt")
    paths = validate_receipt(receipt_path, receipt)
    before = receipt["before"]
    after = receipt["after"]
    for key, rec in after.items():
        p = Path(rec["path"])
        reject_symlink(p, key)
        if not p.exists() or sha256_file(p) != rec["sha256"]:
            raise InstallError(f"{key} has post-install drift; refusing rollback")
    owned = paths["owned"]
    quarantine = Path(str(owned) + ".rollback-quarantine")
    reject_symlink(quarantine, "rollback quarantine", must_exist=False)
    if not owned.exists() or owned.is_symlink():
        raise InstallError("owned root is missing or symlinked")
    if quarantine.exists():
        raise InstallError("rollback quarantine already exists")
    for key, rec in before.items():
        if key == "workbuddy_dir":
            continue
        p = Path(rec["path"])
        if rec.get("exists"):
            shutil.copy2(rec["backup"], p, follow_symlinks=False)
            os.chmod(p, int(rec["mode"], 8))
        elif p.exists():
            p.unlink()
    if before["workbuddy_config"].get("exists") is False and paths["workbuddy_config"].exists():
        paths["workbuddy_config"].unlink()
    if before["workbuddy_dir"].get("created_by_installer") is True and paths["workbuddy_dir"].exists():
        try:
            paths["workbuddy_dir"].rmdir()
        except OSError:
            pass
    if owned.exists():
        owned.rename(quarantine)
    print(json.dumps({"status": "rolled_back", "quarantine": str(quarantine)}, sort_keys=True, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install or roll back the local WorkBuddy to LingTai bridge.")
    sub = parser.add_subparsers(dest="cmd")
    for name in ("plan", "apply"):
        p = sub.add_parser(name)
        p.add_argument("--agent-dir", required=True)
        p.add_argument("--workbuddy-project", required=True)
    p = sub.add_parser("rollback")
    p.add_argument("--receipt", required=True)
    parser.add_argument("--agent-dir")
    parser.add_argument("--workbuddy-project")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "rollback":
            return rollback(args)
        if args.cmd == "apply" or args.apply:
            if not args.agent_dir or not args.workbuddy_project:
                raise InstallError("--agent-dir and --workbuddy-project are required")
            return apply(args)
        if args.cmd == "plan" or args.cmd is None:
            if not args.agent_dir or not args.workbuddy_project:
                raise InstallError("--agent-dir and --workbuddy-project are required")
            return plan(args)
        raise InstallError("unknown command")
    except InstallError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
