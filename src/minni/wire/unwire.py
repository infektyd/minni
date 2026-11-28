"""Surgical per-host unwire & live MCP cleanup for `minni uninstall`.

Removes Minni wiring from a host's config files, hook files, containers,
wrappers, bridges, rules, and skills without ever deleting shared host configs
(`~/.claude.json`, `~/.codex/config.toml`, `~/.gemini/settings.json`, etc.) or
any non-Minni hooks, MCP servers, or agent instructions (`AGENTS.md`, `CLAUDE.md`,
`GEMINI.md`).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

from minni.file_lock import is_process_alive
from minni.wire.registry import HOST_SURFACE_CATALOG, expand_for_home
from minni.wire.wired import (
    HOST_ID_TO_AGENT_ID,
    normalize_host_target,
)

_MINNI_HOOK_MARKERS: tuple[str, ...] = (
    "minni-cursor.sh",
    "minni-hook.sh",
    "codex-hook.js",
    "grok-hook.js",
    "cursor-hook.js",
    "gemini-hook.js",
    "antigravity-hook.js",
    "kilocode-hook.js",
    "/.minni/plugin/",
    "/Minni@Minni/",
    "/minni@minni/",
    "plugins/local/minni/",
    "sovereign-memory",
)

_DEDICATED_MINNI_HOOK_PATHS: frozenset[str] = frozenset(
    {
        ".grok/hooks/minni.json",
        ".gemini/config/plugins/minni/hooks.json",
    }
)


def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    orig_mode = mode
    if orig_mode is None and path.exists():
        try:
            orig_mode = path.stat().st_mode & 0o777
        except OSError:
            orig_mode = 0o600
    fd, tmp_name = tempfile.mkstemp(prefix=".minni-unwire-", dir=str(path.parent))
    try:
        if orig_mode is not None:
            os.fchmod(fd, orig_mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _remove_path(path: Path, *, dry_run: bool, actions: list[dict[str, str]]) -> bool:
    if not (path.exists() or path.is_symlink()):
        return False
    if dry_run:
        actions.append({"action": "would_remove", "path": str(path)})
        return True
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    actions.append({"action": "removed", "path": str(path)})
    return True


def _prune_empty_minni_dirs(path: Path, stop_at: Path, *, dry_run: bool) -> None:
    if dry_run:
        return
    cur = path
    stop_resolved = stop_at.resolve()
    while cur != cur.parent:
        try:
            if cur.resolve() == stop_resolved:
                break
        except OSError:
            break
        if cur.is_dir():
            try:
                next(cur.iterdir())
                break
            except StopIteration:
                try:
                    cur.rmdir()
                except OSError:
                    break
            except OSError:
                break
        else:
            break
        cur = cur.parent


def _strip_json_dotted_key(
    path: Path,
    dotted_key: str,
    *,
    dry_run: bool,
    actions: list[dict[str, str]],
) -> bool:
    """Remove `dotted_key` (e.g. `mcpServers.minni` or `mcp.minni`) from a JSON file."""
    if not path.is_file():
        return False
    try:
        raw = path.read_text(encoding="utf-8")
        doc = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(doc, dict):
        return False

    parts = [p for p in dotted_key.split(".") if p]
    if not parts:
        return False

    cur: Any = doc
    for part in parts[:-1]:
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    if not isinstance(cur, dict):
        return False

    leaf = parts[-1]
    removed_any = False
    for cand in (leaf, "sovereign-memory", "sovereign_memory"):
        if cand in cur:
            if not dry_run:
                cur.pop(cand, None)
            removed_any = True
    if not removed_any:
        return False

    if dry_run:
        actions.append({"action": "would_strip_json_key", "path": str(path), "key": dotted_key})
        return True

    _atomic_write_text(path, json.dumps(doc, indent=2) + "\n")
    actions.append({"action": "stripped_json_key", "path": str(path), "key": dotted_key})
    return True


def _strip_toml_mcp_section(
    path: Path,
    table_key: str,
    *,
    dry_run: bool,
    actions: list[dict[str, str]],
) -> bool:
    """Surgically remove `[<table_key>]` and `[<table_key>.*]` sections from a TOML file."""
    if not path.is_file():
        return False
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return False

    table_keys = [table_key]
    if table_key.endswith(".minni"):
        prefix = table_key[: -len(".minni")]
        table_keys.extend([f"{prefix}.sovereign-memory", f"{prefix}.sovereign_memory"])

    updated = raw
    for tk in table_keys:
        sec_pat = re.compile(
            rf"(?ms)^\[{re.escape(tk)}(?:\.[^\]]+)?\][^\n]*\n.*?(?=^\[|\Z)"
        )
        updated = sec_pat.sub("", updated)
        inline_pat = re.compile(rf"(?m)^{re.escape(tk)}\s*=.*\n?")
        updated = inline_pat.sub("", updated)

    if updated == raw:
        return False

    cleaned = updated.strip("\n")
    final_text = (cleaned + "\n") if cleaned else ""
    try:
        # Validate result if source was valid TOML.
        tomllib.loads(raw)
        if final_text:
            tomllib.loads(final_text)
    except tomllib.TOMLDecodeError:
        pass

    if dry_run:
        actions.append({"action": "would_strip_toml_section", "path": str(path), "key": table_key})
        return True

    _atomic_write_text(path, final_text)
    actions.append({"action": "stripped_toml_section", "path": str(path), "key": table_key})
    return True


def _is_minni_hook_command(value: object) -> bool:
    if not isinstance(value, str):
        return False
    low = value.lower()
    return any(marker.lower() in low for marker in _MINNI_HOOK_MARKERS)


def _filter_hook_value(node: Any) -> tuple[Any, bool]:
    """Recursively strip ONLY Minni hook entries from a parsed hooks JSON structure."""
    if isinstance(node, list):
        kept: list[Any] = []
        changed = False
        for item in node:
            if isinstance(item, dict):
                cmd = item.get("command")
                if _is_minni_hook_command(cmd):
                    changed = True
                    continue
                inner_hooks = item.get("hooks")
                if isinstance(inner_hooks, list):
                    new_inner, inner_changed = _filter_hook_value(inner_hooks)
                    if inner_changed:
                        changed = True
                        if not new_inner:
                            continue
                        copied = dict(item)
                        copied["hooks"] = new_inner
                        kept.append(copied)
                        continue
                # Check any other string fields pointing directly at minni hooks
                if any(_is_minni_hook_command(item.get(k)) for k in ("script", "path", "entry")):
                    changed = True
                    continue
                new_item, item_changed = _filter_hook_value(item)
                if item_changed:
                    changed = True
                kept.append(new_item)
            elif _is_minni_hook_command(item):
                changed = True
                continue
            else:
                kept.append(item)
        return kept, changed

    if isinstance(node, dict):
        changed = False
        out: dict[str, Any] = {}
        for k, v in node.items():
            if isinstance(v, (list, dict)):
                nv, c = _filter_hook_value(v)
                if c:
                    changed = True
                out[k] = nv
            else:
                out[k] = v
        return out, changed

    return node, False


def _strip_hooks_json(
    path: Path,
    *,
    home: Path,
    dry_run: bool,
    actions: list[dict[str, str]],
) -> bool:
    """Remove dedicated Minni hooks files OR strip only Minni entries from shared hooks.json."""
    try:
        rel = str(path.relative_to(home)).replace("\\", "/")
    except ValueError:
        rel = ""
    if rel in _DEDICATED_MINNI_HOOK_PATHS:
        removed = _remove_path(path, dry_run=dry_run, actions=actions)
        if removed and path.parent.name == "minni":
            _prune_empty_minni_dirs(path.parent, home, dry_run=dry_run)
        return removed

    if not path.is_file():
        return False
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(doc, dict):
        return False
    filtered, changed = _filter_hook_value(doc)
    if not changed:
        return False
    if dry_run:
        actions.append({"action": "would_strip_hooks", "path": str(path)})
        return True
    _atomic_write_text(path, json.dumps(filtered, indent=2) + "\n")
    actions.append({"action": "stripped_hooks", "path": str(path)})
    return True


def _strip_claude_marketplace(
    path: Path,
    *,
    home: Path,
    dry_run: bool,
    actions: list[dict[str, str]],
) -> bool:
    """Remove Minni's local Claude marketplace dir or plugins entry cleanly."""
    marketplace_root = home / ".claude" / "local-marketplaces" / "minni"
    changed = False
    if marketplace_root.exists() or marketplace_root.is_symlink():
        changed = _remove_path(marketplace_root, dry_run=dry_run, actions=actions) or changed
    if path.is_file():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            doc = None
        if isinstance(doc, dict) and isinstance(doc.get("plugins"), list):
            kept = [
                p for p in doc["plugins"]
                if not (isinstance(p, dict) and p.get("name") == "minni")
            ]
            if len(kept) != len(doc["plugins"]):
                if dry_run:
                    actions.append({"action": "would_strip_marketplace_entry", "path": str(path)})
                else:
                    doc["plugins"] = kept
                    _atomic_write_text(path, json.dumps(doc, indent=2) + "\n")
                    actions.append({"action": "stripped_marketplace_entry", "path": str(path)})
                changed = True
    return changed


def _unwire_extra_host_artifacts(
    host_id: str,
    *,
    home: Path,
    dry_run: bool,
    actions: list[dict[str, str]],
) -> None:
    """Remove secondary Minni-only install artifacts per host beyond core catalog paths."""
    if host_id == "claude-code":
        _remove_path(home / ".claude" / "plugins" / "cache" / "minni", dry_run=dry_run, actions=actions)
    elif host_id == "codex":
        _remove_path(home / ".codex" / "plugins" / "cache" / "minni", dry_run=dry_run, actions=actions)
        _remove_path(home / ".codex" / "skills" / "astra-minni", dry_run=dry_run, actions=actions)
    elif host_id == "kilocode":
        _remove_path(home / ".config" / "kilo" / "plugins" / "minni", dry_run=dry_run, actions=actions)
    elif host_id == "antigravity":
        _remove_path(home / ".gemini" / "extensions" / "minni", dry_run=dry_run, actions=actions)
        _remove_path(home / ".gemini" / "antigravity-cli" / "plugins" / "minni", dry_run=dry_run, actions=actions)
        _remove_path(home / ".agents" / "plugins" / "minni@minni", dry_run=dry_run, actions=actions)
        # Strip only Minni hooks inside ~/.gemini/settings.json if any exist (never touch D1 hooks).
        _strip_hooks_json(home / ".gemini" / "settings.json", home=home, dry_run=dry_run, actions=actions)


def _canonical_agent_set_for_host(host_id: str) -> set[str]:
    agent_id = HOST_ID_TO_AGENT_ID.get(host_id, host_id)
    aliases = {agent_id, host_id}
    if agent_id == "claude-code":
        aliases.update({"claudecode", "claude"})
    elif agent_id == "grok-build":
        aliases.add("grok")
    elif agent_id == "gemini":
        aliases.update({"antigravity", "agy"})
    elif agent_id == "kilocode":
        aliases.add("kilo")
    return {a.lower() for a in aliases}


def _read_ps_command(pid: int) -> str | None:
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return out or None


def stop_agent_mcp_processes(
    agent_id: str,
    *,
    host_ids: list[str] | None = None,
    home: Path | None = None,
    minni_home: Path | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Stop live `server.js` MCP processes owned by `agent_id` via verified runtime leases."""
    resolved_home = Path(home) if home is not None else Path.home()
    resolved_minni = Path(minni_home) if minni_home is not None else (resolved_home / ".minni")

    target_agents = {agent_id.strip().lower()}
    if host_ids:
        for hid in host_ids:
            target_agents |= _canonical_agent_set_for_host(hid)

    lease_dirs = [resolved_minni / "run" / "mcp-servers"]
    for cand in resolved_minni.iterdir() if resolved_minni.is_dir() else []:
        if cand.is_dir() and cand.name.endswith("-vault"):
            lease_dirs.append(cand / ".runtime" / "mcp-servers")

    results: list[dict[str, Any]] = []
    seen_pids: set[int] = set()
    for ldir in lease_dirs:
        if not ldir.is_dir():
            continue
        for lease_path in sorted(ldir.glob("*.json")):
            try:
                doc = json.loads(lease_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(doc, dict):
                continue
            lease_agent = str(doc.get("agent_id") or "").strip().lower()
            if lease_agent not in target_agents:
                continue
            pid = doc.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or pid == os.getpid():
                continue
            if pid in seen_pids:
                continue
            seen_pids.add(pid)
            cmd = _read_ps_command(pid)
            expected_realpath = str(doc.get("realpath") or "")
            is_server_proc = bool(
                cmd
                and (
                    "server.js" in cmd
                    or (expected_realpath and expected_realpath in cmd)
                )
            )
            if not is_server_proc:
                # Stale lease file whose PID exited or was reused by another program.
                if not dry_run:
                    lease_path.unlink(missing_ok=True)
                continue
            if dry_run:
                results.append({"pid": pid, "agent_id": lease_agent, "action": "would_stop"})
                continue
            signal_sent = "SIGTERM"
            try:
                os.kill(pid, signal.SIGTERM)
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline and is_process_alive(pid):
                    time.sleep(0.05)
                if is_process_alive(pid):
                    os.kill(pid, signal.SIGKILL)
                    signal_sent = "SIGKILL"
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                results.append(
                    {"pid": pid, "agent_id": lease_agent, "action": "error", "error": str(exc)}
                )
                continue
            lease_path.unlink(missing_ok=True)
            results.append({"pid": pid, "agent_id": lease_agent, "action": f"stopped_{signal_sent}"})

    return results


def unwire_host(
    host_id: str,
    *,
    home: Path | None = None,
    minni_home: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Surgically detach Minni wiring from every catalog surface of `host_id`."""
    resolved_home = Path(home) if home is not None else Path.home()
    resolved_minni = Path(minni_home) if minni_home is not None else (resolved_home / ".minni")
    norm = normalize_host_target(host_id)
    canonical_host = norm["host_id"] or host_id.strip().lower()
    hspec = HOST_SURFACE_CATALOG.get(canonical_host)
    if hspec is None:
        return {
            "host_id": canonical_host,
            "ok": False,
            "error": f"unknown host surface catalog id: {host_id}",
            "actions": [],
        }

    actions: list[dict[str, str]] = []
    for surf in hspec.get("surfaces", []):
        if not isinstance(surf, dict):
            continue
        kind = str(surf.get("kind") or "")
        if kind == "mcp_view_mirrors":
            for raw_vp in surf.get("paths") or []:
                vp = Path(expand_for_home(str(raw_vp), home=resolved_home))
                _strip_json_dotted_key(vp, "mcpServers.minni", dry_run=dry_run, actions=actions)
            continue

        raw_path = str(surf.get("path") or "")
        if "{base_semver}" in raw_path:
            # Handle any semver variants under the marketplace dir cleanly below.
            spath = Path(
                expand_for_home(raw_path.replace("{base_semver}", "0.0.0"), home=resolved_home)
            )
        else:
            spath = Path(expand_for_home(raw_path, home=resolved_home))

        if kind in ("mcp_json", "claude_plugin_registry"):
            key = str(surf.get("key") or "mcpServers.minni")
            _strip_json_dotted_key(spath, key, dry_run=dry_run, actions=actions)
        elif kind == "claude_marketplace":
            _strip_claude_marketplace(spath, home=resolved_home, dry_run=dry_run, actions=actions)
        elif kind == "mcp_toml":
            key = str(surf.get("key") or "mcp_servers.minni")
            _strip_toml_mcp_section(spath, key, dry_run=dry_run, actions=actions)
        elif kind == "hooks_json":
            _strip_hooks_json(spath, home=resolved_home, dry_run=dry_run, actions=actions)
        elif kind in (
            "plugin_container",
            "commands_dir",
            "launcher_wrapper",
            "hook_wrapper",
            "js_bridge",
            "rules_md",
        ):
            _remove_path(spath, dry_run=dry_run, actions=actions)
        elif kind == "skill_copy":
            _remove_path(spath, dry_run=dry_run, actions=actions)
            if spath.parent.name == "astra-minni":
                _prune_empty_minni_dirs(spath.parent, resolved_home, dry_run=dry_run)

    if canonical_host == "muse":
        _strip_json_dotted_key(
            resolved_home / ".muse" / "config.json",
            "mcpServers.minni",
            dry_run=dry_run,
            actions=actions,
        )

    _unwire_extra_host_artifacts(
        canonical_host,
        home=resolved_home,
        dry_run=dry_run,
        actions=actions,
    )

    return {
        "host_id": canonical_host,
        "agent_id": str(hspec.get("agent_id") or canonical_host),
        "ok": True,
        "dry_run": dry_run,
        "actions": actions,
    }


__all__ = [
    "stop_agent_mcp_processes",
    "unwire_host",
]
