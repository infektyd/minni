"""Refresh registered Muse/Devin plain-JSON MCP bindings, not host integrations.

No discovery/activation, native hooks, pruning, or session management. Other
custom formats remain explicitly unsupported until their contracts are known.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import tempfile

from minni.wire.manifest import PayloadManifest, sha256_file, utc_now_iso
from minni.wire.paths import is_safe_version_segment, plugin_base
from minni.wire.platform import CANONICAL_FLEET
from minni.wire.wired import WireRecord, upsert_wire

_CUSTOM = {"muse": ".muse/mcp.json", "devin": ".config/devin/mcp_config.json"}
_CUSTOM_ALLOWED = {
    "muse": (".muse/mcp.json", ".muse/config.json", ".config/muse/settings.json"),
    "devin": (".config/devin/mcp_config.json", ".config/devin/config.json"),
}


def _args_resolve_to_target(entry: dict, target_root: Path | None, base: Path) -> bool:
    """Return True if preserved custom args already resolve to target_root/dist/server.js."""
    if target_root is None:
        return False
    args = entry.get("args")
    if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
        return False
    script_arg = Path(args[-1]).expanduser()
    target_server = target_root / "dist/server.js"
    if script_arg == target_server:
        return True
    if script_arg == base / "current/dist/server.js":
        current_target = _installer_current_target(base)
        if current_target is not None and target_root.exists():
            try:
                return current_target.resolve() == target_root.resolve()
            except OSError:
                return False
        return False
    try:
        if (
            script_arg.name == "server.js"
            and script_arg.parent.name == "dist"
            and script_arg.exists()
            and target_server.exists()
        ):
            return script_arg.resolve() == target_server.resolve()
    except OSError:
        return False
    return False


def wire_report_root(text: str) -> Path | None:
    """Accept a unique installer result root, never guess from directory age."""
    decoder = json.JSONDecoder()
    roots = set()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            doc, _ = decoder.raw_decode(text[index:])
        except ValueError:
            continue
        if not isinstance(doc, dict) or not {"schema", "status", "results"} <= doc.keys():
            continue
        root, version = doc.get("install_root"), doc.get("payload_version")
        if isinstance(root, str) and isinstance(version, str) and Path(root).name == version:
            roots.add(root)
        else:
            roots.add(None)
    if len(roots) != 1 or None in roots:
        return None
    return Path(roots.pop())


def _version_root(root: Path, base: Path) -> bool:
    # Name check reuses the canonical wire contract (paths.is_safe_version_segment),
    # which accepts the prerelease/dev names dev_version produces (e.g.
    # `0.6.0rc1+git.<sha>`). Containment, symlink, and manifest checks below stay.
    return (root.is_absolute() and root.parent.resolve() == base.resolve()
            and is_safe_version_segment(root.name))


def _payload(root: Path, base: Path) -> PayloadManifest:
    if not _version_root(root, base) or root.is_symlink():
        raise ValueError("unsupported payload root")
    server = root / "dist/server.js"
    if server.is_symlink() or not server.is_file() or (root / "dist").is_symlink():
        raise ValueError("payload server missing or symlinked")
    manifest = PayloadManifest.load(root / "payload-manifest.json")
    if manifest.version != root.name:
        raise ValueError("payload manifest version differs from directory")
    if manifest.files.get("dist/server.js") != sha256_file(server):
        raise ValueError("payload server hash mismatch")
    return manifest


def _replace(path: Path, content: bytes, mode: int) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".minni-refresh-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _installer_current_target(base: Path) -> Path | None:
    """Payload the installer last blessed via the `current` pointer, or None.

    `current` is written by install_payload on every real release install
    (never for local/dev versions, never on dry runs), so it is
    installer-ordered — but it is NOT chronology: version names carry git
    hashes (`0.5.0+git.<hash>`), and no string or PEP 440 comparison of those
    names can establish newest. Only a validated pointer counts: it must be a
    symlink resolving inside the plugin base to a version dir whose manifest
    verifies. Anything else (absent, non-symlink, loop, outside the base,
    unverifiable bytes) is untrustworthy and yields None. Read-only.
    """
    link = base / "current"
    try:
        if not link.is_symlink():
            return None
        target = link.resolve()
        _payload(target, base)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return None
    return target


def _no_installer_target(record: dict, old_root: Path, base: Path, *, dry_run: bool) -> dict:
    """Verdict for a registered binding when the installer supplied no target.

    A custom-only fleet (wire skipped: nothing to wire) is not a redeploy
    failure. The binding is checked against its own registered root, which is
    verified above. Supported claims only:
    - binding tracks the validated installer `current` pointer -> nothing to
      do (skipped as already current);
    - otherwise -> skipped, reporting that the binding matches its verified
      payload and no target was supplied. A validated `current` pointer is
      named with the explicit `--new-root` remedy; without one, no
      newest/already-current language is used at all. Custom bindings are
      never moved automatically: the installer did not order it.
    """
    current = _installer_current_target(base)
    if current is not None and old_root.resolve() == current.resolve():
        reason = (
            "registered MCP binding tracks the installer's current payload "
            f"({current.name}); no installer target supplied"
        )
    elif current is not None:
        reason = (
            f"registered binding matches its verified payload {old_root.name}; "
            f"the installer current pointer names {current.name} — pass "
            "custom_refresh --new-root with an existing verified payload to move it "
            "(never moved automatically)"
        )
    else:
        reason = (
            "registered MCP binding matches its verified payload; "
            "no installer target supplied and no validated installer pointer"
        )
    status = "dry-run" if dry_run else "skipped"
    return {"platform": record.get("platform"), "status": status, "reason": reason}


def _check_record(record: dict) -> None:
    rows = json.loads((plugin_base() / "wired.json").read_text())["wires"]
    matches = [row for row in rows if row.get("platform") == record.get("platform")
               and row.get("config_path") == record.get("config_path")]
    if matches != [record]:
        raise ValueError("registered custom binding changed during validation")


def _archive_dir_for_base(base: Path) -> Path:
    from datetime import UTC, datetime

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    arch = base.parent / "archive" / stamp / "custom_refresh"
    arch.mkdir(parents=True, exist_ok=True)
    return arch


def _sweep_legacy_minni_backups(config: Path, arch_dir: Path) -> None:
    for p in config.parent.glob(f"{config.name}.minni-backup-*"):
        if p.is_file():
            shutil.move(str(p), str(arch_dir / p.name))


def _refresh(
    record: dict,
    new_root: Path | None,
    *,
    dry_run: bool,
    archive_first: bool = False,
) -> dict:
    platform = record.get("platform")
    result = {"platform": platform, "status": "skipped"}
    if platform not in _CUSTOM:
        return {**result, "reason": "unsupported custom host/config format"}
    home = Path(os.environ.get("HOME") or Path.home())
    try:
        from minni.wire.wired import is_host_uninstalled
        if is_host_uninstalled(str(platform), home=home):
            return {**result, "reason": "host uninstalled"}
    except Exception:
        pass
    config = Path(str(record.get("config_path", "")))
    allowed_configs = {home / rel for rel in _CUSTOM_ALLOWED.get(platform, (_CUSTOM[platform],))}
    if config not in allowed_configs or config.is_symlink():
        return {**result, "reason": "unsupported custom config location or symlink"}
    if not config.is_file():
        return {**result, "reason": "registered custom config absent"}
    original = config.read_bytes()
    data = json.loads(original)
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers"), dict):
        raise ValueError("custom MCP configuration malformed")
    entry = data["mcpServers"].get("minni")
    if entry is None:
        return {**result, "reason": "Minni binding absent; no activation"}
    if entry is False:
        return {**result, "reason": "Minni binding disabled; preserved"}
    if not isinstance(entry, dict):
        raise ValueError("custom Minni binding malformed")
    if entry.get("enabled") is False or entry.get("disabled") is True:
        return {**result, "reason": "Minni binding disabled; preserved"}
    if not shutil.which(platform):
        return {**result, "reason": "custom host executable unavailable"}
    command = entry.get("command")
    if (not isinstance(command, str) or Path(command).name not in {"node", "nodejs"}
            or entry.get("type", "stdio") != "stdio"
            or entry.get("transport", "stdio") != "stdio" or entry.get("url")):
        return {**result, "reason": "unsupported custom MCP launcher/transport"}
    if not shutil.which(command):
        raise ValueError("custom MCP node launcher unavailable")
    base = plugin_base()
    old_root = Path(str(record.get("install_root", "")))
    if entry.get("args") != [str(old_root / "dist/server.js")]:
        if old_root.exists() or old_root.is_symlink():
            _payload(old_root, base)
        target_root = new_root if new_root is not None else _installer_current_target(base)
        if _args_resolve_to_target(entry, target_root, base):
            assert target_root is not None
            manifest = _payload(target_root, base)
            if old_root == target_root and record.get("version") == manifest.version:
                return {**result, "reason": "custom MCP arguments already resolve to current payload; preserved"}
            if dry_run:
                return {
                    "platform": platform,
                    "status": "dry-run",
                    "reason": "custom MCP arguments already resolve to target payload; registry record would be updated",
                    "notes": [],
                }
            _check_record(record)
            upsert_wire(
                WireRecord(
                    platform=platform,
                    config_path=str(config),
                    install_root=str(target_root),
                    version=manifest.version,
                    workspace=record.get("workspace"),
                    wired_at=utc_now_iso(),
                ),
                expected_record=record,
            )
            return {
                **result,
                "reason": "custom MCP arguments differ from registered payload; preserved and registry record updated",
            }
        _payload(old_root, base)
        return {**result, "reason": "custom MCP arguments differ from registered payload; preserved"}
    _payload(old_root, base)
    if new_root is None:
        # Custom-only fleet (wire skipped: nothing to wire) is not a redeploy
        # failure. The binding was verified against its registered root above;
        # assess it there rather than failing for a target nobody supplied.
        return _no_installer_target(record, old_root, base, dry_run=dry_run)
    if (dry_run and _version_root(new_root, base)
            and not new_root.exists() and not new_root.is_symlink()):
        return {**result, "status": "dry-run", "target_validation": "not_validated",
                "reason": "refresh planned after installer creates target; target payload not yet validated"}
    manifest = _payload(new_root, base)
    entry["args"] = [str(new_root / "dist/server.js")]
    cwd = entry.get("cwd")
    notes = []
    if isinstance(cwd, str) and _version_root(Path(cwd), base):
        try:
            _payload(Path(cwd), base)
        except (OSError, ValueError, KeyError, TypeError):
            notes.append("cwd preserved: existing directory is not a verified Minni payload")
        else:
            if archive_first:
                entry.pop("cwd", None)
            else:
                entry["cwd"] = str(new_root)
    if json.loads(original) == data:
        # Verified binding already the exact target: never rewrite the operator
        # configuration, never write a backup.
        if old_root == new_root and record.get("version") == manifest.version:
            return {**result, "reason": "registered MCP binding already current"}
        if dry_run:
            return {"platform": platform, "status": "dry-run",
                    "reason": "registry record lags a binding that already targets the payload",
                    "notes": notes}
        # Binding exact, registry lagging (e.g. a prior run wrote the config but
        # failed before registry publication): repair Minni's own registry row
        # without touching operator configuration or writing a backup.
        _check_record(record)
        upsert_wire(WireRecord(platform=platform, config_path=str(config),
                    install_root=str(new_root), version=manifest.version,
                    workspace=record.get("workspace"), wired_at=utc_now_iso()),
                    expected_record=record)
        return {**result, "reason": "registered MCP binding already exact target; registry record repaired without rewriting configuration"}
    replacement = (json.dumps(data, indent=2) + "\n").encode()
    if dry_run:
        return {"platform": platform, "status": "dry-run", "reason": "would refresh registered MCP binding", "notes": notes}
    from minni.wire.cutover import _check_host_lockfile
    lock_hit = _check_host_lockfile(home, str(platform), config, retries=3)
    if lock_hit:
        raise ValueError(f"DEFERRED_RUNNING_HOST_DELTA: lockfile present for {platform} ({config}): {lock_hit}")
    _check_record(record)
    mode = stat.S_IMODE(config.stat().st_mode)
    if archive_first:
        arch_dir = _archive_dir_for_base(base)
        _sweep_legacy_minni_backups(config, arch_dir)
        backup_fd, backup_name = tempfile.mkstemp(prefix=config.name + ".minni-backup-", dir=arch_dir)
    else:
        backup_fd, backup_name = tempfile.mkstemp(prefix=config.name + ".minni-backup-", dir=config.parent)
    with os.fdopen(backup_fd, "wb") as backup:
        backup.write(original)
    # Optimistic concurrency check avoids overwriting edits made while validating.
    if config.read_bytes() != original:
        raise ValueError("custom config changed during validation; backup retained")
    _replace(config, replacement, mode)
    try:
        if config.read_bytes() != replacement:
            raise ValueError("custom config readback differs")
        upsert_wire(WireRecord(platform=platform, config_path=str(config),
                    install_root=str(new_root), version=manifest.version,
                    workspace=record.get("workspace"), wired_at=utc_now_iso()),
                    expected_record=record)
    except Exception:
        if config.read_bytes() == replacement:
            _replace(config, original, mode)
        raise
    return {"platform": platform, "status": "refreshed", "backup": backup_name,
            "runtime": "not_probed", "native_hooks": "unchanged", "notes": notes}


def refresh_custom_wires(
    *,
    dry_run: bool = False,
    new_root: Path | None = None,
    archive_first: bool = False,
) -> dict:
    base = plugin_base()
    results = []
    try:
        registry = base / "wired.json"
        data = json.loads(registry.read_text()) if registry.exists() else {"wires": []}
        records = data.get("wires")
        if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
            raise ValueError("wire registry malformed")
    except Exception as exc:
        return {"name": "custom_mcp_refresh", "exit_code": 1, "reason": f"wire registry unreadable ({type(exc).__name__})"}
    use_archive = archive_first or int(data.get("schema_version") or data.get("schema") or 1) >= 2
    target = Path(new_root) if new_root is not None else None
    for record in records:
        if record.get("platform") in CANONICAL_FLEET:
            continue
        try:
            results.append(_refresh(record, target, dry_run=dry_run, archive_first=use_archive))
        except Exception as exc:
            results.append({"platform": record.get("platform"), "status": "failed",
                            "error": str(exc),
                            "reason": f"custom refresh failed ({type(exc).__name__}); configuration backup retained if a write was attempted"})
    return {"name": "custom_mcp_refresh", "exit_code": int(any(row["status"] == "failed" for row in results)),
            "results": results,
            "skipped": all(row["status"] in {"skipped", "dry-run"} for row in results)}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    target_args = parser.add_mutually_exclusive_group()
    target_args.add_argument("--new-root", type=Path)
    target_args.add_argument("--wire-report", type=Path)
    args = parser.parse_args()
    target = args.new_root
    if args.wire_report is not None:
        target = wire_report_root(args.wire_report.read_text())
    result = refresh_custom_wires(dry_run=args.dry_run, new_root=target)
    print(json.dumps(result, indent=2))
    raise SystemExit(result["exit_code"])
