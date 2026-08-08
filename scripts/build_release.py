#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path

VERSION = "0.1.0"
ARCHIVE_NAME = f"workbuddy-lingtai-bridge-macos-v{VERSION}.zip"
IGNORED_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", "dist"}
FIXED_TIME = (2026, 1, 1, 0, 0, 0)
EXPECTED_FILES = {
    "ARCHITECTURE.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "README.md",
    "SECURITY.md",
    "config/lingtai-init-snippet.example.json",
    "config/lingtai-mcp-registry.example.jsonl",
    "config/workbuddy.mcp.example.json",
    "install-macos.sh",
    "pyproject.toml",
    "scripts/build_release.py",
    "scripts/install_macos.py",
    "src/workbuddy_lingtai_bridge/__init__.py",
    "src/workbuddy_lingtai_bridge/__main__.py",
    "src/workbuddy_lingtai_bridge/errors.py",
    "src/workbuddy_lingtai_bridge/jsonio.py",
    "src/workbuddy_lingtai_bridge/licc.py",
    "src/workbuddy_lingtai_bridge/locks.py",
    "src/workbuddy_lingtai_bridge/safety.py",
    "src/workbuddy_lingtai_bridge/schemas.py",
    "src/workbuddy_lingtai_bridge/server.py",
    "src/workbuddy_lingtai_bridge/spool.py",
    "tests/test_bridge_acceptance.py",
    "tests/test_installer_release.py",
}
EXECUTABLE_FILES = {"install-macos.sh", "scripts/build_release.py", "scripts/install_macos.py"}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def public_files(root: Path) -> list[Path]:
    found = []
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if any(part in IGNORED_DIRS for part in rel.parts):
            continue
        rel_text = rel.as_posix()
        if p.is_symlink():
            raise SystemExit(f"release tree contains symlink: {rel_text}")
        if p.is_dir():
            continue
        if not p.is_file():
            raise SystemExit(f"release tree contains unexpected path type: {rel_text}")
        if rel_text not in EXPECTED_FILES:
            raise SystemExit(f"release tree contains unexpected file: {rel_text}")
        actual_mode = stat.S_IMODE(p.stat().st_mode)
        expected_mode = 0o755 if rel_text in EXECUTABLE_FILES else 0o644
        if actual_mode != expected_mode:
            raise SystemExit(f"release file has unsafe mode: {rel_text} {actual_mode:04o}")
        found.append(rel_text)
    missing = sorted(EXPECTED_FILES - set(found))
    if missing:
        raise SystemExit(f"release tree missing expected files: {', '.join(missing)}")
    return [root / rel for rel in sorted(found)]


def build(root: Path) -> dict:
    dist = root / "dist"
    dist.mkdir(exist_ok=True)
    archive = dist / ARCHIVE_NAME
    manifest_path = dist / f"{ARCHIVE_NAME}.manifest.json"
    sha_path = dist / f"{ARCHIVE_NAME}.sha256"
    if archive.exists():
        archive.unlink()
    files = public_files(root)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in files:
            rel = p.relative_to(root).as_posix()
            info = zipfile.ZipInfo(f"workbuddy-lingtai-bridge-{VERSION}/{rel}", FIXED_TIME)
            info.external_attr = (0o755 if os.access(p, os.X_OK) else 0o644) << 16
            data = p.read_bytes()
            zf.writestr(info, data)
    manifest = {
        "archive": archive.name,
        "sha256": sha256(archive),
        "files": [{"path": p.relative_to(root).as_posix(), "sha256": sha256(p), "mode": f"{stat.S_IMODE(p.stat().st_mode):04o}"} for p in files],
    }
    manifest_path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    sha_path.write_text(f"{manifest['sha256']}  {archive.name}\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-deterministic", action="store_true")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    first = build(root)
    if args.check_deterministic:
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td) / "repo"
            shutil.copytree(root, tmp_root, ignore=shutil.ignore_patterns("dist", ".git", "__pycache__", ".pytest_cache", ".mypy_cache"))
            second = build(tmp_root)
        if second["sha256"] != first["sha256"]:
            raise SystemExit("determinism check failed")
    print(json.dumps(first, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
