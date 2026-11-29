"""wired.json upsert under flock (§4.4 step 7)."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from minni.wire.manifest import utc_now_iso
from minni.wire.paths import plugin_base, user_home


HOST_ID_TO_AGENT_ID: dict[str, str] = {
    "claude-code": "claude-code",
    "claude-desktop": "claude-code",
    "codex": "codex",
    "grok-build": "grok-build",
    "antigravity": "gemini",
    "cursor": "cursor",
    "kilocode": "kilocode",
    "devin": "devin",
    "muse": "muse",
}

HOST_ID_TO_PLATFORM: dict[str, str] = {
    "claude-code": "claude-code",
    "claude-desktop": "claude-desktop",
    "codex": "codex",
    "grok-build": "grok",
    "antigravity": "gemini",
    "cursor": "cursor",
    "kilocode": "kilo",
    "devin": "devin",
    "muse": "muse",
}

_HOST_TARGET_ALIASES: dict[str, str] = {
    "claude": "claude-code",
    "claudecode": "claude-code",
    "claude-code": "claude-code",
    "claude_code": "claude-code",
    "claude-desktop": "claude-desktop",
    "claude_desktop": "claude-desktop",
    "desktop": "claude-desktop",
    "codex": "codex",
    "grok": "grok-build",
    "grok-build": "grok-build",
    "grok_build": "grok-build",
    "grokbuild": "grok-build",
    "gemini": "antigravity",
    "agy": "antigravity",
    "antigravity": "antigravity",
    "cursor": "cursor",
    "kilo": "kilocode",
    "kilocode": "kilocode",
    "devin": "devin",
    "muse": "muse",
}

_HOST_WIRE_PLATFORM_ALIASES: dict[str, tuple[str, ...]] = {
    "claude-code": ("claude-code", "claude", "claudecode"),
    "claude-desktop": ("claude-desktop", "claude_desktop"),
    "codex": ("codex",),
    "grok-build": ("grok", "grok-build"),
    "antigravity": ("gemini", "agy", "antigravity"),
    "cursor": ("cursor",),
    "kilocode": ("kilo", "kilocode"),
    "devin": ("devin",),
    "muse": ("muse",),
}


def normalize_host_target(target: str) -> dict[str, str | None]:
    """Resolve any host/platform/agent alias into catalog host_id, platform, and agent_id."""
    raw = str(target or "").strip().lower()
    host_id = _HOST_TARGET_ALIASES.get(raw)
    if host_id is not None:
        return {
            "target": raw,
            "host_id": host_id,
            "platform": HOST_ID_TO_PLATFORM.get(host_id, host_id),
            "agent_id": HOST_ID_TO_AGENT_ID.get(host_id, host_id),
        }
    return {
        "target": raw,
        "host_id": None,
        "platform": raw or None,
        "agent_id": raw or None,
    }


def host_ids_for_agent(agent_id: str) -> list[str]:
    """Return all catalog host IDs that share the given canonical agent_id."""
    norm = str(agent_id or "").strip().lower()
    if norm in _HOST_TARGET_ALIASES:
        canonical_agent = HOST_ID_TO_AGENT_ID[_HOST_TARGET_ALIASES[norm]]
    else:
        canonical_agent = norm
    return [
        hid for hid, aid in HOST_ID_TO_AGENT_ID.items() if aid == canonical_agent
    ]


def wired_platforms_for_host(host_id: str) -> tuple[str, ...]:
    """Return all `wires[].platform` names associated with a catalog host_id."""
    norm = _HOST_TARGET_ALIASES.get(str(host_id or "").strip().lower(), str(host_id or "").strip().lower())
    return _HOST_WIRE_PLATFORM_ALIASES.get(norm, (norm,) if norm else ())


def _wired_paths(home: Path | None = None) -> tuple[Path, Path]:
    base = (Path(home).expanduser() / ".minni" / "plugin") if home is not None else plugin_base()
    return base / "wired.json", base / "wired.lock"


@dataclass(frozen=True)
class WireRecord:
    platform: str
    config_path: str
    install_root: str
    version: str
    workspace: str | None
    wired_at: str


def _detect_out_of_band(pre_write_gen: int, start_gen: int) -> str | None:
    if pre_write_gen != start_gen:
        return "wired.json generation changed since read; possible out-of-band edit"
    return None


def _load_wired(path: Path) -> dict:
    if not path.exists():
        return {"schema": 1, "generation": 0, "wires": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("schema", 1)
    data.setdefault("generation", 0)
    data.setdefault("wires", [])
    return data



def _wire_entry(record: WireRecord) -> dict:
    return {
        "platform": record.platform,
        "config_path": record.config_path,
        "install_root": record.install_root,
        "version": record.version,
        "workspace": record.workspace,
        "wired_at": record.wired_at,
    }

def upsert_wire(
    record: WireRecord,
    *,
    dry_run: bool = False,
    expected_record: dict | None = None,
) -> tuple[dict, str | None]:
    """Return (updated wired.json dict, warning or None)."""
    wired_json = plugin_base() / "wired.json"
    wired_lock = plugin_base() / "wired.lock"
    warning: str | None = None

    if dry_run:
        # A dry run must not write to HOME at all — and the mkdir + O_CREAT
        # on the lock file below ARE writes (measured: dry-run `wire all` on
        # a payload-present source tree left ~/.minni/plugin/wired.lock in a
        # pristine HOME). An unlocked read is acceptable for a preview; the
        # write path below still takes the exclusive lock.
        data = _load_wired(wired_json)
        wires: list[dict] = list(data.get("wires", []))
        if expected_record is not None:
            matches = [wire for wire in wires
                       if wire.get("platform") == record.platform
                       and wire.get("config_path") == record.config_path]
            if matches != [expected_record]:
                raise ValueError("wire registration changed before publication")
        entry = _wire_entry(record)
        replaced = False
        for idx, wire in enumerate(wires):
            if (
                wire.get("platform") == record.platform
                and wire.get("config_path") == record.config_path
            ):
                wires[idx] = entry
                replaced = True
                break
        if not replaced:
            wires.append(entry)
        data["wires"] = wires
        _clear_uninstalled_in_doc(data, record.platform)
        data["generation"] = int(data.get("generation", 0)) + 1
        return data, warning

    wired_json.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(wired_lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data = _load_wired(wired_json)
        start_gen = int(data.get("generation", 0))
        wires: list[dict] = list(data.get("wires", []))
        if expected_record is not None:
            matches = [wire for wire in wires
                       if wire.get("platform") == record.platform
                       and wire.get("config_path") == record.config_path]
            if matches != [expected_record]:
                raise ValueError("wire registration changed before publication")
        entry = _wire_entry(record)
        replaced = False
        for idx, wire in enumerate(wires):
            if (
                wire.get("platform") == record.platform
                and wire.get("config_path") == record.config_path
            ):
                wires[idx] = entry
                replaced = True
                break
        if not replaced:
            wires.append(entry)
        data["wires"] = wires
        _clear_uninstalled_in_doc(data, record.platform)
        data["generation"] = start_gen + 1
        pre_write = _load_wired(wired_json)
        warning = _detect_out_of_band(
            int(pre_write.get("generation", 0)),
            start_gen,
        )
        if warning:
            print(f"[wire] warning: {warning}", file=sys.stderr)

        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=wired_json.parent, prefix=".wired-", suffix=".json",
        )
        os.close(tmp_fd)
        try:
            Path(tmp_path).write_text(
                json.dumps(data, indent=2) + "\n", encoding="utf-8",
            )
            os.replace(tmp_path, wired_json)
        finally:
            if Path(tmp_path).exists():
                Path(tmp_path).unlink(missing_ok=True)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    return data, warning


def wired_record(platform: str) -> dict | None:
    """The most recent wire record for a platform, or None if never wired."""
    data = _load_wired(plugin_base() / "wired.json")
    for wire in reversed(data.get("wires", [])):
        if isinstance(wire, dict) and wire.get("platform") == platform:
            return wire
    return None


def wired_install_roots() -> set[str]:
    data = _load_wired(plugin_base() / "wired.json")
    roots = {
        str(w.get("install_root", ""))
        for w in data.get("wires", [])
        if isinstance(w, dict) and w.get("install_root")
    }
    active_root = data.get("active_root")
    if isinstance(active_root, str) and active_root:
        roots.add(active_root)
    return roots


def build_wired_v2(
    *,
    active_version: str,
    base_semver: str = "0.6.0",
    git_commit_sha: str = "",
    home: Path | None = None,
    existing: dict | None = None,
) -> dict:
    """Construct a Schema v2 `wired.json` document with expanded absolute paths (§4.2, `N7`)."""
    from minni.wire.registry import expand_host_surface_catalog, resolve_home

    resolved_home = resolve_home(home)
    base = resolved_home / ".minni" / "plugin"
    prior = existing if isinstance(existing, dict) else _load_wired(base / "wired.json")
    generation = int(prior.get("generation", 0)) + 1
    hosts = expand_host_surface_catalog(home=resolved_home, base_semver=base_semver)

    # Preserve any previously recorded ui_scanner_gate, workspace_pinned_by_operator, or uninstall status
    prior_hosts = prior.get("hosts")
    prior_uninstalled = (
        dict(prior.get("uninstalled_hosts"))
        if isinstance(prior.get("uninstalled_hosts"), dict)
        else {}
    )
    if isinstance(prior_hosts, dict):
        for host_id, prior_host in prior_hosts.items():
            if host_id in hosts and isinstance(prior_host, dict):
                if "ui_scanner_gate" in prior_host and isinstance(prior_host["ui_scanner_gate"], dict):
                    hosts[host_id]["ui_scanner_gate"] = dict(prior_host["ui_scanner_gate"])
                if "workspace_pinned_by_operator" in prior_host:
                    hosts[host_id]["workspace_pinned_by_operator"] = bool(
                        prior_host["workspace_pinned_by_operator"]
                    )
                if prior_host.get("status") == "uninstalled":
                    hosts[host_id]["status"] = "uninstalled"
                    for extra_key in ("uninstalled_at", "uninstalled_level"):
                        if extra_key in prior_host:
                            hosts[host_id][extra_key] = prior_host[extra_key]
    for host_id, meta in prior_uninstalled.items():
        if host_id in hosts and isinstance(hosts[host_id], dict):
            hosts[host_id]["status"] = "uninstalled"
            if isinstance(meta, dict):
                if "uninstalled_at" in meta:
                    hosts[host_id]["uninstalled_at"] = meta["uninstalled_at"]
                if "level" in meta:
                    hosts[host_id]["uninstalled_level"] = meta["level"]

    active_root = str(base / active_version) if active_version else str(prior.get("active_root") or "")
    stable_root = str(base / "current")
    doc = {
        "schema_version": 2,
        "schema": 2,
        "generation": generation,
        "active_version": active_version,
        "base_semver": base_semver,
        "git_commit_sha": git_commit_sha,
        "active_root": active_root,
        "stable_root": stable_root,
        "updated_at": utc_now_iso(),
        "hosts": hosts,
        "wires": list(prior.get("wires", [])),
    }
    if prior_uninstalled:
        doc["uninstalled_hosts"] = prior_uninstalled
    return doc


def save_wired_v2(
    data: dict,
    *,
    home: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Atomically persist a Schema v2 `wired.json` document under `wired.lock`."""
    from minni.wire.registry import resolve_home

    if dry_run:
        return data
    base = resolve_home(home) / ".minni" / "plugin"
    wired_json = base / "wired.json"
    wired_lock = base / "wired.lock"
    base.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(wired_lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=base, prefix=".wired-", suffix=".json",
        )
        os.close(tmp_fd)
        try:
            Path(tmp_path).write_text(
                json.dumps(data, indent=2) + "\n", encoding="utf-8",
            )
            os.replace(tmp_path, wired_json)
        finally:
            if Path(tmp_path).exists():
                Path(tmp_path).unlink(missing_ok=True)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
    return data


def record_ui_scanner_gate(
    host_id: str,
    *,
    container_mode: str,
    evidence: str,
    verified: bool = True,
    home: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Record operator UI-scanner verification in `wired.json` v2 (`R4-3`)."""
    from minni.wire.registry import resolve_home

    if host_id not in ("antigravity", "cursor"):
        raise ValueError(f"ui_scanner_gate only applies to antigravity or cursor, got {host_id!r}")
    if container_mode not in ("symlink_subtrees", "staged_copy"):
        raise ValueError(f"invalid container_mode {container_mode!r}; expected symlink_subtrees or staged_copy")

    resolved_home = resolve_home(home)
    wired_json = resolved_home / ".minni" / "plugin" / "wired.json"
    existing = _load_wired(wired_json)
    if existing.get("schema_version") != 2 or not isinstance(existing.get("hosts"), dict):
        data = build_wired_v2(
            active_version=str(existing.get("active_version") or ""),
            base_semver=str(existing.get("base_semver") or "0.6.0"),
            git_commit_sha=str(existing.get("git_commit_sha") or ""),
            home=resolved_home,
            existing=existing,
        )
    else:
        data = dict(existing)
        data["generation"] = int(data.get("generation", 0)) + 1
        data["updated_at"] = utc_now_iso()

    gate_record = {
        "container_mode": container_mode,
        "verified": bool(verified),
        "verified_at": utc_now_iso() if verified else None,
        "probe_evidence": str(evidence),
    }
    host_entry = dict(data["hosts"].get(host_id, {}))
    host_entry["ui_scanner_gate"] = gate_record
    surfaces = []
    for surf in host_entry.get("surfaces", []):
        if isinstance(surf, dict) and surf.get("kind") == "plugin_container":
            surf = dict(surf)
            surf["container_mode"] = container_mode if verified else "staged_copy"
        surfaces.append(surf)
    host_entry["surfaces"] = surfaces
    data["hosts"][host_id] = host_entry
    return save_wired_v2(data, home=resolved_home, dry_run=dry_run)


def effective_container_mode(host_id: str, wired_data: dict | None = None) -> str:
    from minni.wire.registry import effective_container_mode as _effective_mode

    return _effective_mode(host_id, wired_data)


def retire_platform(platform: str, *, dry_run: bool = False) -> tuple[dict, int]:
    """Remove all wired.json rows for ``platform``. Return (data, removed_count).

    Used when wire skips a platform for missing host config root so a zombie
    record cannot keep a lagging install_root "active" forever.
    """
    wired_json = plugin_base() / "wired.json"
    wired_lock = plugin_base() / "wired.lock"
    if dry_run:
        # Same no-write contract as upsert_wire's dry-run path: no mkdir,
        # no lock-file creation. Unlocked read is fine for a preview.
        data = _load_wired(wired_json)
        wires = list(data.get("wires", []))
        kept = [w for w in wires if str(w.get("platform") or "") != platform]
        data["wires"] = kept
        return data, len(wires) - len(kept)
    wired_json.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(wired_lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data = _load_wired(wired_json)
        start_gen = int(data.get("generation", 0))
        wires: list[dict] = list(data.get("wires", []))
        kept = [w for w in wires if str(w.get("platform") or "") != platform]
        removed = len(wires) - len(kept)
        if removed == 0:
            data["wires"] = kept
            return data, removed
        data["wires"] = kept
        data["generation"] = start_gen + 1
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=wired_json.parent, prefix=".wired-", suffix=".json",
        )
        os.close(tmp_fd)
        try:
            Path(tmp_path).write_text(
                json.dumps(data, indent=2) + "\n", encoding="utf-8",
            )
            os.replace(tmp_path, wired_json)
        finally:
            if Path(tmp_path).exists():
                Path(tmp_path).unlink(missing_ok=True)
        return data, removed
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _clear_uninstalled_in_doc(data: dict, target: str) -> bool:
    """Clear `"uninstalled"` state for any catalog host matching `target`. Return True if changed."""
    norm = normalize_host_target(target)
    host_id = norm.get("host_id")
    if not host_id:
        return False
    changed = False
    uninstalled_hosts = data.get("uninstalled_hosts")
    if isinstance(uninstalled_hosts, dict) and host_id in uninstalled_hosts:
        uninstalled_hosts.pop(host_id, None)
        changed = True
        if not uninstalled_hosts:
            data.pop("uninstalled_hosts", None)
    hosts = data.get("hosts")
    if isinstance(hosts, dict) and isinstance(hosts.get(host_id), dict):
        entry = hosts[host_id]
        if entry.get("status") == "uninstalled":
            entry["status"] = "wired"
            changed = True
        for extra_key in ("uninstalled_at", "uninstalled_level"):
            if extra_key in entry:
                entry.pop(extra_key, None)
                changed = True
    return changed


def uninstalled_host_ids(
    wired_data: dict | None = None,
    *,
    home: Path | None = None,
) -> set[str]:
    """Return all catalog host IDs marked `"uninstalled"` in wired.json."""
    if wired_data is None:
        wired_json, _ = _wired_paths(home)
        wired_data = _load_wired(wired_json)
    found: set[str] = set()
    if not isinstance(wired_data, dict):
        return found
    uninstalled_map = wired_data.get("uninstalled_hosts")
    if isinstance(uninstalled_map, dict):
        for host_id, meta in uninstalled_map.items():
            if not isinstance(meta, dict) or meta.get("status", "uninstalled") == "uninstalled":
                norm = normalize_host_target(str(host_id))
                found.add(str(norm.get("host_id") or host_id))
    hosts = wired_data.get("hosts")
    if isinstance(hosts, dict):
        for host_id, entry in hosts.items():
            if isinstance(entry, dict) and entry.get("status") == "uninstalled":
                norm = normalize_host_target(str(host_id))
                found.add(str(norm.get("host_id") or host_id))
    return found


def is_host_uninstalled(
    target: str,
    wired_data: dict | None = None,
    *,
    home: Path | None = None,
) -> bool:
    """Return True if the resolved catalog host for `target` is marked uninstalled."""
    norm = normalize_host_target(target)
    host_id = norm.get("host_id")
    if not host_id:
        return False
    return host_id in uninstalled_host_ids(wired_data=wired_data, home=home)


def mark_host_uninstalled(
    target: str,
    *,
    level: int = 1,
    home: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Mark `target` host as `"status": "uninstalled"` and prune its `wires` rows."""
    norm = normalize_host_target(target)
    host_id = norm.get("host_id")
    if not host_id:
        raise ValueError(f"unknown uninstall host target: {target!r}")
    platforms = set(wired_platforms_for_host(host_id))
    wired_json, wired_lock = _wired_paths(home)
    now = utc_now_iso()

    def _mutate(data: dict) -> dict:
        wires = [
            w for w in list(data.get("wires", []))
            if not (isinstance(w, dict) and str(w.get("platform") or "").strip().lower() in platforms)
        ]
        data["wires"] = wires
        uninstalled_map = dict(data.get("uninstalled_hosts") or {})
        uninstalled_map[host_id] = {
            "status": "uninstalled",
            "level": int(level),
            "uninstalled_at": now,
            "agent_id": norm.get("agent_id") or host_id,
        }
        data["uninstalled_hosts"] = uninstalled_map
        hosts = data.get("hosts")
        if isinstance(hosts, dict):
            entry = dict(hosts.get(host_id) or {})
            entry["agent_id"] = norm.get("agent_id") or host_id
            entry["status"] = "uninstalled"
            entry["uninstalled_at"] = now
            entry["uninstalled_level"] = int(level)
            hosts[host_id] = entry
        data["generation"] = int(data.get("generation", 0)) + 1
        data["updated_at"] = now
        return data

    if dry_run:
        return _mutate(_load_wired(wired_json))

    wired_json.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(wired_lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data = _mutate(_load_wired(wired_json))
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=wired_json.parent, prefix=".wired-", suffix=".json",
        )
        os.close(tmp_fd)
        try:
            Path(tmp_path).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, wired_json)
        finally:
            if Path(tmp_path).exists():
                Path(tmp_path).unlink(missing_ok=True)
        return data
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def reinstate_host(
    target: str,
    *,
    home: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Clear `"uninstalled"` state for `target` host during single-target install."""
    wired_json, wired_lock = _wired_paths(home)
    if dry_run:
        data = _load_wired(wired_json)
        if _clear_uninstalled_in_doc(data, target):
            data["generation"] = int(data.get("generation", 0)) + 1
            data["updated_at"] = utc_now_iso()
        return data

    if not wired_json.exists():
        return _load_wired(wired_json)

    wired_json.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(wired_lock), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data = _load_wired(wired_json)
        if not _clear_uninstalled_in_doc(data, target):
            return data
        data["generation"] = int(data.get("generation", 0)) + 1
        data["updated_at"] = utc_now_iso()
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=wired_json.parent, prefix=".wired-", suffix=".json",
        )
        os.close(tmp_fd)
        try:
            Path(tmp_path).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_path, wired_json)
        finally:
            if Path(tmp_path).exists():
                Path(tmp_path).unlink(missing_ok=True)
        return data
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def make_record(
    platform: str,
    config_path: Path,
    install_root: Path,
    version: str,
    workspace: str | None,
) -> WireRecord:
    return WireRecord(
        platform=platform,
        config_path=str(config_path.expanduser()),
        install_root=str(install_root),
        version=version,
        workspace=workspace,
        wired_at=utc_now_iso(),
    )