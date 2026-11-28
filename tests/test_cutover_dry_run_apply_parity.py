"""Parity gate test: dry-run vs. live apply across wire/cutover.py surface kinds & states."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil

import pytest

from minni.wire.cutover import execute_atomic_cutover
from minni.wire.manifest import sha256_file

pytestmark = pytest.mark.gate

TARGET_VER = "0.6.0+git.cafebabe"
TARGET_SHA = "c" * 40


def _seed_plugin_version(base: Path, ver: str, sha: str) -> Path:
    vdir = base / ver
    (vdir / "dist").mkdir(parents=True, exist_ok=True)
    tools_json = json.dumps([{"name": f"minni_tool_{i}"} for i in range(12)])
    (vdir / "dist" / "server.js").write_text(
        "import readline from 'node:readline';\n"
        f"const TOOLS = {tools_json};\n"
        "const rl = readline.createInterface({ input: process.stdin });\n"
        "rl.on('line', (line) => {\n"
        "  if (!line.trim()) return;\n"
        "  const msg = JSON.parse(line);\n"
        "  if (msg.method === 'initialize') {\n"
        "    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { protocolVersion: '2024-11-05', capabilities: {}, serverInfo: { name: 'minni', version: '0.6.0' } } }) + '\\n');\n"
        "  } else if (msg.method === 'tools/list') {\n"
        "    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { tools: TOOLS } }) + '\\n');\n"
        "    process.exit(0);\n"
        "  }\n"
        "});\n",
        encoding="utf-8",
    )
    (vdir / "dist" / "hook.js").write_text(
        "process.stdout.write(JSON.stringify({ continue: true }) + '\\n');\n",
        encoding="utf-8",
    )
    (vdir / "dist" / "minni-afm-helper").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (vdir / "dist" / "minni-afm-helper").chmod(0o755)
    for sub in ("skills", "commands", "hooks"):
        (vdir / sub).mkdir(parents=True, exist_ok=True)
        (vdir / sub / "marker.txt").write_text(ver, encoding="utf-8")
    (vdir / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (vdir / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "minni", "version": "0.6.0"}),
        encoding="utf-8",
    )
    (vdir / "package.json").write_text(
        json.dumps({"name": "minni-multi-plugin", "version": "0.6.0", "type": "module"}),
        encoding="utf-8",
    )
    (vdir / "payload-manifest.json").write_text(
        json.dumps({
            "schema": 1,
            "version": ver,
            "git_sha": sha,
            "built_at": "2026-10-31T12:00:00Z",
            "node_engine": ">=20",
            "files": {"dist/server.js": sha256_file(vdir / "dist" / "server.js")},
        }),
        encoding="utf-8",
    )
    return vdir


def _seed_base_home(home: Path, *, with_launcher: bool = True) -> Path:
    plugin_dir = home / ".minni" / "plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    vdir = _seed_plugin_version(plugin_dir, TARGET_VER, TARGET_SHA)
    if with_launcher:
        wrapper = home / ".agents" / "bin" / "mcp-env-run"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text("#!/bin/sh\nexec \"$@\"\n", encoding="utf-8")
        wrapper.chmod(0o755)
    return vdir


def _snapshot_tree(root: Path) -> dict[str, tuple[str, str]]:
    """Byte-level snapshot of a directory tree (handles symlinks, files, dirs, permissions)."""
    snap: dict[str, tuple[str, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        snap[f"d:{rel_dir}"] = ("dir", "")
        for name in list(dirnames) + list(filenames):
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            if full.is_symlink():
                snap[rel] = ("symlink", os.readlink(full))
            elif full.is_file():
                digest = hashlib.sha256(full.read_bytes()).hexdigest()
                mode = oct(full.stat().st_mode & 0o777)
                snap[rel] = ("file", f"{mode}:{digest}")
    return snap


def _apply_mutation(home: Path, surface_kind: str, state: str) -> None:
    if surface_kind == "mcp_json":
        target = home / ".claude.json"
        if state == "absent":
            return
        if state == "valid_regular":
            target.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        elif state == "dangling_symlink":
            target.symlink_to(home / "nonexistent-target.json")
        elif state == "dir_where_file_expected":
            target.mkdir(parents=True, exist_ok=True)
        elif state == "invalid_utf8":
            target.write_bytes(b"\xff\xfe\x80\x81")
        return

    if surface_kind == "mcp_toml":
        target = home / ".codex" / "config.toml"
        target.parent.mkdir(parents=True, exist_ok=True)
        if state == "absent":
            return
        if state == "valid_regular":
            target.write_text("[mcp_servers]\n", encoding="utf-8")
        elif state == "dangling_symlink":
            target.symlink_to(home / "nonexistent-target.toml")
        elif state == "dir_where_file_expected":
            target.mkdir(parents=True, exist_ok=True)
        elif state == "invalid_utf8":
            target.write_bytes(b"\xff\xfe\x80\x81")
        return

    if surface_kind == "hooks_json":
        target = home / ".claude" / "settings.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        if state == "absent":
            return
        if state == "valid_regular":
            target.write_text(json.dumps({"hooks": {}}), encoding="utf-8")
        elif state == "dangling_symlink":
            target.symlink_to(home / "nonexistent-settings.json")
        elif state == "dir_where_file_expected":
            target.mkdir(parents=True, exist_ok=True)
        elif state == "invalid_utf8":
            target.write_bytes(b"\xff\xfe\x80\x81")
        return

    if surface_kind == "commands_dir":
        target = home / ".gemini" / "commands" / "minni"
        target.parent.mkdir(parents=True, exist_ok=True)
        if state == "absent":
            return
        if state == "file_where_dir_expected":
            target.write_text("not a symlink", encoding="utf-8")
        elif state == "dir_where_file_expected":
            target.mkdir(parents=True, exist_ok=True)
            (target / "stale.toml").write_text("x = 1\n", encoding="utf-8")
        return

    if surface_kind == "claude_plugin_registry":
        target = home / ".claude" / "plugins" / "installed_plugins.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        if state == "absent":
            return
        if state == "valid_regular":
            target.write_text(json.dumps({"version": 2, "plugins": {}}), encoding="utf-8")
        elif state == "dangling_symlink":
            target.symlink_to(home / "nonexistent-installed.json")
        elif state == "dir_where_file_expected":
            target.mkdir(parents=True, exist_ok=True)
        elif state == "invalid_utf8":
            target.write_bytes(b"\xff\xfe\x80\x81")
        return

    if surface_kind == "plugin_container":
        target = home / ".cursor" / "plugins" / "local" / "minni"
        target.parent.mkdir(parents=True, exist_ok=True)
        if state == "absent":
            return
        if state == "dangling_symlink":
            target.symlink_to(home / "nonexistent-container")
        elif state == "file_where_dir_expected":
            target.write_text("regular file not a dir", encoding="utf-8")
        return

    if surface_kind == "launcher_wrapper":
        wrapper = home / ".agents" / "bin" / "mcp-env-run"
        if state == "missing":
            if wrapper.exists() or wrapper.is_symlink():
                wrapper.unlink()
        elif state == "non_executable":
            wrapper.chmod(0o644)
        return

    raise AssertionError(f"Unhandled case: {surface_kind}/{state}")


CASES = [
    ("mcp_json", "absent"),
    ("mcp_json", "valid_regular"),
    ("mcp_json", "dangling_symlink"),
    ("mcp_json", "dir_where_file_expected"),
    ("mcp_json", "invalid_utf8"),
    ("mcp_toml", "absent"),
    ("mcp_toml", "valid_regular"),
    ("mcp_toml", "dangling_symlink"),
    ("mcp_toml", "dir_where_file_expected"),
    ("mcp_toml", "invalid_utf8"),
    ("hooks_json", "absent"),
    ("hooks_json", "valid_regular"),
    ("hooks_json", "dangling_symlink"),
    ("hooks_json", "dir_where_file_expected"),
    ("hooks_json", "invalid_utf8"),
    ("commands_dir", "absent"),
    ("commands_dir", "file_where_dir_expected"),
    ("commands_dir", "dir_where_file_expected"),
    ("claude_plugin_registry", "absent"),
    ("claude_plugin_registry", "valid_regular"),
    ("claude_plugin_registry", "dangling_symlink"),
    ("claude_plugin_registry", "dir_where_file_expected"),
    ("claude_plugin_registry", "invalid_utf8"),
    ("plugin_container", "absent"),
    ("plugin_container", "dangling_symlink"),
    ("plugin_container", "file_where_dir_expected"),
    ("launcher_wrapper", "missing"),
    ("launcher_wrapper", "non_executable"),
]


@pytest.mark.parametrize(("surface_kind", "state"), CASES)
def test_cutover_dry_run_apply_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    surface_kind: str,
    state: str,
) -> None:
    seed_home = tmp_path / "seed"
    _seed_base_home(seed_home, with_launcher=True)
    _apply_mutation(seed_home, surface_kind, state)

    home_dry = tmp_path / "home_dry"
    home_apply = tmp_path / "home_apply"
    shutil.copytree(seed_home, home_dry, symlinks=True)
    shutil.copytree(seed_home, home_apply, symlinks=True)

    dry_vdir = home_dry / ".minni" / "plugin" / TARGET_VER
    before_dry = _snapshot_tree(home_dry)

    dry_outcome = execute_atomic_cutover(
        home=home_dry,
        target_version=TARGET_VER,
        target_git_sha=TARGET_SHA,
        dry_run=True,
        payload_ref_dir=dry_vdir,
    )
    after_dry = _snapshot_tree(home_dry)
    assert after_dry == before_dry, f"dry-run mutated home_dry for {surface_kind}/{state}"
    assert dry_outcome.plan is not None
    assert dry_outcome.plan.get("probes_not_run") == ["scratch_containers", "behavioral_probe"]

    # Keep the real Node behavioral probe on a representative apply case; fast-path
    # it on the remaining matrix rows so the 28-case parity gate finishes well under 10s
    # while still exercising real launcher file checks, Step 4 flip, Step 5 convergence,
    # and Step 6 rollback.
    if (surface_kind, state) != ("mcp_json", "valid_regular"):
        monkeypatch.setattr(
            "minni.wire.cutover.run_behavioral_probe",
            lambda *_args, **_kwargs: (True, "ok"),
        )

    apply_outcome = execute_atomic_cutover(
        home=home_apply,
        target_version=TARGET_VER,
        target_git_sha=TARGET_SHA,
        dry_run=False,
    )

    dry_would_abort = bool(dry_outcome.plan["would_abort"])
    apply_failed = bool(
        apply_outcome.aborted_pre_flip
        or apply_outcome.rolled_back
        or apply_outcome.exit_code != 0
    )
    assert dry_would_abort == apply_failed, (
        f"parity mismatch for {surface_kind}/{state}: "
        f"dry_would_abort={dry_would_abort} (dry={dry_outcome.would_abort}) vs "
        f"apply_failed={apply_failed} (status={apply_outcome.status}, msg={apply_outcome.message})"
    )
