"""Built-in two-level agent uninstall for Minni.

Level 1 (`minni uninstall <target>`):
    Detaches host MCP/hook/container/wrapper/grant surfaces, stops live MCP
    server processes owned by the target, marks wired.json & principals
    uninstalled so bulk sync/propagation skips the host and no other agent can
    silently adopt the retired identity, and expires open proposed
    candidate_packets / pending handoff_leases — leaving `<agent>-vault/` and
    all shared `.db` contributions intact.

Level 2 (`minni uninstall <target> --purge-personal`):
    Everything in Level 1 PLUS deletes the agent's personal `<agent>-vault/`,
    `identities/<agent>/`, hook-audit timestamps, ping leases, legacy `_*watch`
    dirs, strips its vault root from sibling `principals/*.json`, and purges
    ONLY personal vault/identity rows from `minni.db` (`documents.path` under
    `<agent>-vault` and its cascading chunk/FTS/link/cursor/read rows) while
    preserving 100% of shared learnings, shared vault docs, threads, episodic
    events, and terminal candidate history.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_VALID_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_RESERVED_TARGETS = frozenset({
    "main",
    "shared",
    "system",
    "local",
    "default",
    "unknown-agent",
})
_TERMINAL_PLAN_STATUSES = frozenset({
    "completed",
    "done",
    "archived",
    "cancelled",
    "canceled",
    "abandoned",
    "superseded",
    "closed",
})
_STATUS_LINE_RE = re.compile(r"(?im)^(?:\*\*)?status(?:\*\*)?\s*:\s*(.+?)\s*$")
_SQL_CHUNK = 400


@dataclass
class UninstallReport:
    target: str
    agent_id: str
    hosts: list[str] = field(default_factory=list)
    level: int = 1
    dry_run: bool = False
    principal_retired: bool = False
    active_siblings_remaining: list[str] = field(default_factory=list)
    stopped_processes: list[dict[str, Any]] = field(default_factory=list)
    unwired_hosts: list[dict[str, Any]] = field(default_factory=list)
    expired_candidate_packets: int = 0
    expired_handoff_leases: int = 0
    personal_vault: str = ""
    archive_path: str | None = None
    removed_paths: list[str] = field(default_factory=list)
    stripped_principals: list[str] = field(default_factory=list)
    purged_db_counts: dict[str, int] = field(default_factory=dict)
    faiss_marked_dirty: bool = False
    today_refreshed: bool = False
    daemon_reloaded: bool = False
    reinstall_hint: str = ""
    shared_data_preserved: str = (
        "Shared learnings, learnings_fts, learning_documents, learning_links, "
        "shared vault/, threads, episodic_events, and terminal candidate history preserved."
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%SZ")


def _personal_vault_dir(minni_home: Path, agent_id: str) -> Path:
    vault_name = (
        "claudecode-vault"
        if agent_id in {"claudecode", "claude-code"}
        else f"{agent_id}-vault"
    )
    vault_dir = minni_home / vault_name
    shared_vault = minni_home / "vault"
    if vault_dir.name == "vault" or vault_dir == shared_vault:
        raise ValueError(f"Refusing to resolve shared vault as personal vault for {agent_id!r}")
    return vault_dir


def _extract_plan_status(text: str) -> str | None:
    lines = text.splitlines()
    scan_lines = lines[:40]
    for raw in scan_lines:
        m = _STATUS_LINE_RE.match(raw.strip())
        if m:
            val = m.group(1).strip().strip("\"'`").split()[0].lower() if m.group(1).strip() else ""
            if val:
                return val.rstrip(",;")
    return None


def _find_non_terminal_plans(vault_dir: Path) -> list[str]:
    plans_dir = vault_dir / "wiki" / "plans"
    if not plans_dir.is_dir():
        return []
    active: list[str] = []
    for p in sorted(plans_dir.rglob("*.md")):
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if not text.strip():
            continue
        status = _extract_plan_status(text)
        if status is None or status not in _TERMINAL_PLAN_STATUSES:
            active.append(str(p))
    return active


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r[1]) for r in rows}


def _batched_delete_by_column(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    values: list[Any],
    *,
    dry_run: bool,
) -> int:
    cols = _table_columns(conn, table)
    if column not in cols or not values:
        return 0
    total = 0
    for i in range(0, len(values), _SQL_CHUNK):
        chunk = values[i : i + _SQL_CHUNK]
        placeholders = ",".join("?" for _ in chunk)
        if dry_run:
            row = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column} IN ({placeholders})",
                chunk,
            ).fetchone()
            total += int(row[0] or 0) if row else 0
        else:
            cur = conn.execute(
                f"DELETE FROM {table} WHERE {column} IN ({placeholders})",
                chunk,
            )
            total += int(cur.rowcount or 0)
    return total


def _batched_delete_memory_links(
    conn: sqlite3.Connection,
    doc_ids: list[Any],
    *,
    dry_run: bool,
) -> int:
    cols = _table_columns(conn, "memory_links")
    if "source_doc_id" not in cols or "target_doc_id" not in cols or not doc_ids:
        return 0
    total = 0
    if dry_run:
        seen_clauses: list[str] = []
        params: list[Any] = []
        for i in range(0, len(doc_ids), _SQL_CHUNK):
            chunk = doc_ids[i : i + _SQL_CHUNK]
            ph = ",".join("?" for _ in chunk)
            seen_clauses.append(f"(source_doc_id IN ({ph}) OR target_doc_id IN ({ph}))")
            params.extend(chunk)
            params.extend(chunk)
        where = " OR ".join(seen_clauses)
        row = conn.execute(f"SELECT COUNT(*) FROM memory_links WHERE {where}", params).fetchone()
        return int(row[0] or 0) if row else 0
    for i in range(0, len(doc_ids), _SQL_CHUNK):
        chunk = doc_ids[i : i + _SQL_CHUNK]
        ph = ",".join("?" for _ in chunk)
        cur = conn.execute(
            f"DELETE FROM memory_links WHERE source_doc_id IN ({ph}) OR target_doc_id IN ({ph})",
            [*chunk, *chunk],
        )
        total += int(cur.rowcount or 0)
    return total


def _matching_personal_doc_ids(
    conn: sqlite3.Connection,
    vault_dir: Path,
    shared_vault_dir: Path,
) -> list[Any]:
    cols = _table_columns(conn, "documents")
    if "doc_id" not in cols or "path" not in cols:
        return []
    prefixes: list[str] = []
    for cand in (vault_dir, vault_dir.resolve()):
        s = str(cand).rstrip("/")
        if s and s not in prefixes:
            prefixes.append(s)
    shared_prefixes = {
        str(shared_vault_dir).rstrip("/"),
        str(shared_vault_dir.resolve()).rstrip("/"),
    }
    doc_ids: list[Any] = []
    seen_ids: set[Any] = set()
    for pref in prefixes:
        pref_slash = pref + "/"
        rows = conn.execute(
            "SELECT doc_id, path FROM documents WHERE path = ? OR substr(path, 1, ?) = ?",
            (pref, len(pref_slash), pref_slash),
        ).fetchall()
        for doc_id, path_val in rows:
            pstr = str(path_val or "")
            if any(pstr == sp or pstr.startswith(sp + "/") for sp in shared_prefixes if sp):
                continue
            if doc_id not in seen_ids:
                seen_ids.add(doc_id)
                doc_ids.append(doc_id)
    return doc_ids


def _identity_family(agent_id: str, target_hosts: list[str]) -> list[str]:
    names = {agent_id, *target_hosts}
    if "claude-code" in names or "claudecode" in names:
        names.update({"claude-code", "claudecode"})
    if "grok" in names or "grok-build" in names:
        names.update({"grok", "grok-build"})
    if "gemini" in names or "antigravity" in names:
        names.update({"gemini", "antigravity"})
    if "kilo" in names or "kilocode" in names:
        names.update({"kilo", "kilocode"})
    return sorted(x for x in names if x)


def _process_database(
    db_path: Path,
    *,
    agent_id: str,
    target_hosts: list[str],
    retire_principal: bool,
    effective_level: int,
    vault_dir: Path,
    minni_home: Path,
    dry_run: bool,
) -> tuple[int, int, dict[str, int], bool]:
    if not db_path.is_file():
        return 0, 0, {}, False

    identities = _identity_family(agent_id, target_hosts)
    identities_lower = [x.lower() for x in identities]
    expired_packets = 0
    expired_leases = 0
    purged_counts: dict[str, int] = {}
    mark_faiss_dirty = False
    now_iso = _utc_iso()

    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        with conn:
            if retire_principal and _table_exists(conn, "candidate_packets"):
                cp_cols = _table_columns(conn, "candidate_packets")
                if {"status", "principal"} <= cp_cols:
                    clauses = []
                    params: list[Any] = []
                    for ident in identities_lower:
                        clauses.append("lower(principal) = ?")
                        params.append(ident)
                        pref = f"{ident}:"
                        clauses.append("substr(lower(principal), 1, ?) = ?")
                        params.extend([len(pref), pref])
                    where = f"status = 'proposed' AND ({' OR '.join(clauses)})"
                    if dry_run:
                        row = conn.execute(
                            f"SELECT COUNT(*) FROM candidate_packets WHERE {where}",
                            params,
                        ).fetchone()
                        expired_packets = int(row[0] or 0) if row else 0
                    else:
                        set_parts = ["status = 'expired'"]
                        set_params: list[Any] = []
                        if "resolved_at" in cp_cols:
                            set_parts.append("resolved_at = ?")
                            set_params.append(now_iso)
                        if "resolved_by" in cp_cols:
                            set_parts.append("resolved_by = ?")
                            set_params.append("minni-uninstall")
                        if "resolution_reason" in cp_cols:
                            set_parts.append("resolution_reason = ?")
                            set_params.append("agent_uninstalled")
                        cur = conn.execute(
                            f"UPDATE candidate_packets SET {', '.join(set_parts)} WHERE {where}",
                            [*set_params, *params],
                        )
                        expired_packets = int(cur.rowcount or 0)

            if retire_principal and _table_exists(conn, "handoff_leases"):
                hl_cols = _table_columns(conn, "handoff_leases")
                if {"status", "to_agent"} <= hl_cols:
                    ph = ",".join("?" for _ in identities_lower)
                    where = f"status = 'pending' AND lower(to_agent) IN ({ph})"
                    if dry_run:
                        row = conn.execute(
                            f"SELECT COUNT(*) FROM handoff_leases WHERE {where}",
                            identities_lower,
                        ).fetchone()
                        expired_leases = int(row[0] or 0) if row else 0
                    else:
                        cur = conn.execute(
                            f"UPDATE handoff_leases SET status = 'expired' WHERE {where}",
                            identities_lower,
                        )
                        expired_leases = int(cur.rowcount or 0)

            if effective_level >= 2:
                shared_vault_dir = minni_home / "vault"
                doc_ids = _matching_personal_doc_ids(conn, vault_dir, shared_vault_dir)
                chunks_deleted = _batched_delete_by_column(
                    conn, "chunk_embeddings", "doc_id", doc_ids, dry_run=dry_run
                )
                fts_deleted = _batched_delete_by_column(
                    conn, "vault_fts", "doc_id", doc_ids, dry_run=dry_run
                )
                links_deleted = _batched_delete_memory_links(conn, doc_ids, dry_run=dry_run)
                ctx_doc_deleted = _batched_delete_by_column(
                    conn, "agent_context", "doc_id", doc_ids, dry_run=dry_run
                )
                docs_deleted = _batched_delete_by_column(
                    conn, "documents", "doc_id", doc_ids, dry_run=dry_run
                )
                ctx_agent_deleted = _batched_delete_by_column(
                    conn, "agent_context", "agent_id", identities, dry_run=dry_run
                )
                reads_deleted = _batched_delete_by_column(
                    conn, "learning_reads", "agent_id", identities, dry_run=dry_run
                )
                cursors_deleted = _batched_delete_by_column(
                    conn, "thread_delivery_cursors", "subscriber_id", identities, dry_run=dry_run
                )
                snapshots_deleted = _batched_delete_by_column(
                    conn, "ax_snapshots", "agent_id", identities, dry_run=dry_run
                )
                onboarding_deleted = _batched_delete_by_column(
                    conn, "onboarding_cache", "agent_id", identities, dry_run=dry_run
                )

                purged_counts = {
                    "documents": docs_deleted,
                    "chunk_embeddings": chunks_deleted,
                    "vault_fts": fts_deleted,
                    "memory_links": links_deleted,
                    "learning_reads": reads_deleted,
                    "thread_delivery_cursors": cursors_deleted,
                    "ax_snapshots": snapshots_deleted,
                    "agent_context": ctx_doc_deleted + ctx_agent_deleted,
                    "onboarding_cache": onboarding_deleted,
                }
                if docs_deleted > 0 or chunks_deleted > 0:
                    mark_faiss_dirty = True
                    if not dry_run and _table_exists(conn, "vector_backends"):
                        vb_cols = _table_columns(conn, "vector_backends")
                        if "dirty_seq" in vb_cols:
                            conn.execute(
                                "UPDATE vector_backends SET dirty_seq = COALESCE(dirty_seq, 0) + 1"
                            )
    finally:
        conn.close()

    return expired_packets, expired_leases, purged_counts, mark_faiss_dirty


def _collect_level2_personal_paths(
    minni_home: Path,
    vault_dir: Path,
    agent_id: str,
    target_hosts: list[str],
) -> list[Path]:
    paths: list[Path] = []
    if vault_dir.exists() or vault_dir.is_symlink():
        paths.append(vault_dir)

    id_names = _identity_family(agent_id, target_hosts)
    identities_dir = minni_home / "identities"
    for name in id_names:
        p = identities_dir / name
        if p.exists() or p.is_symlink():
            paths.append(p)

    hook_audit_dir = minni_home / ".hook-audit-ts"
    if hook_audit_dir.is_dir():
        for name in id_names:
            for item in sorted(hook_audit_dir.glob(f"{name}__*")):
                if item.exists() or item.is_symlink():
                    paths.append(item)

    pings_dir = minni_home / "run" / "pings"
    if pings_dir.is_dir():
        for name in id_names:
            for pat in (name, f"{name}.*", f"{name}-*", f"{name}_*"):
                for item in sorted(pings_dir.glob(pat)):
                    if item not in paths and (item.exists() or item.is_symlink()):
                        paths.append(item)

    watch_names = {f"_{name}watch" for name in id_names}
    if agent_id in {"claudecode", "claude-code"}:
        watch_names.add("_claudewatch")
    for wname in sorted(watch_names):
        wp = minni_home / wname
        if wp.exists() or wp.is_symlink():
            paths.append(wp)

    return paths


def _archive_personal_state(
    minni_home: Path,
    agent_id: str,
    vault_dir: Path,
    target_hosts: list[str],
) -> Path | None:
    sources: list[tuple[Path, str]] = []
    if vault_dir.is_dir() and not vault_dir.is_symlink():
        sources.append((vault_dir, vault_dir.name))
    identities_dir = minni_home / "identities"
    for name in _identity_family(agent_id, target_hosts):
        cand = identities_dir / name
        if cand.is_dir() and not cand.is_symlink():
            sources.append((cand, str(Path("identities") / name)))
    if not sources:
        return None

    dest_root = minni_home / "archives" / "uninstalled" / f"{agent_id}-{_utc_stamp()}"
    dest_root.mkdir(parents=True, exist_ok=True)
    for src, rel in sources:
        dst = dest_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dst, symlinks=True)
    return dest_root


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=False)


def _best_effort_cache_reload(socket_path: Path) -> bool:
    if not socket_path.exists():
        return False
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2.0)
        sock.connect(str(socket_path))
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "cache_reload", "params": {}}) + "\n"
        sock.sendall(payload.encode("utf-8"))
        raw = sock.recv(4096)
        sock.close()
        first_line = raw.decode("utf-8", errors="replace").splitlines()[0].strip() if raw else ""
        resp = json.loads(first_line) if first_line else None
        return isinstance(resp, dict) and "result" in resp and "error" not in resp
    except (OSError, ValueError):
        return False


def _best_effort_today_refresh(minni_home: Path) -> bool:
    try:
        from minni.today_digest import refresh_today_digest_safe

        out = refresh_today_digest_safe(minni_home, bypass_cache=True)
        return out is not None
    except Exception:
        return False


def format_uninstall_summary(report: UninstallReport) -> str:
    mode = "DRY-RUN " if report.dry_run else ""
    lines = [
        f"minni uninstall ({mode}Level {report.level}): {report.target} (agent={report.agent_id})",
        f"  Hosts detached: {', '.join(report.hosts) if report.hosts else 'none'}",
        f"  Principal retired: {'yes' if report.principal_retired else 'no (active sibling remains: ' + ', '.join(report.active_siblings_remaining) + ')'}",
        f"  Live MCP processes stopped: {len(report.stopped_processes)}",
        f"  Open candidates expired: {report.expired_candidate_packets} | Handoff leases expired: {report.expired_handoff_leases}",
    ]
    if report.level >= 2:
        purged_summary = ", ".join(f"{k}={v}" for k, v in report.purged_db_counts.items() if v)
        lines.append(f"  Personal vault purged: {report.personal_vault}")
        if report.archive_path:
            lines.append(f"  Archive saved: {report.archive_path}")
        lines.append(f"  Personal files/dirs removed: {len(report.removed_paths)}")
        lines.append(f"  Personal DB rows purged: {purged_summary or '0'}")
        lines.append(f"  FAISS marked dirty: {'yes' if report.faiss_marked_dirty else 'no'}")
    else:
        lines.append(f"  Personal vault preserved: {report.personal_vault}")
    lines.append(f"  Shared data: {report.shared_data_preserved}")
    if report.reinstall_hint:
        lines.append(f"  Reinstall cleanly with: {report.reinstall_hint}")
    return "\n".join(lines)


def run_uninstall(
    target: str,
    *,
    level: int = 1,
    purge_personal: bool = False,
    dry_run: bool = False,
    archive: bool = False,
    force: bool = False,
    all_hosts: bool = False,
    home: Path | None = None,
    minni_home: Path | None = None,
    socket_path: Path | None = None,
) -> UninstallReport:
    from minni.principal import (
        reinstall_platform_hint,
        retire_agent_principal,
        strip_vault_root_from_principals,
    )
    from minni.wire.unwire import stop_agent_mcp_processes, unwire_host
    from minni.wire.wired import (
        _load_wired,
        host_ids_for_agent,
        mark_host_uninstalled,
        normalize_host_target,
        uninstalled_host_ids,
    )

    cleaned = str(target or "").strip().lower()
    if not cleaned:
        raise ValueError("Uninstall target must be a non-empty host or agent identifier.")
    if cleaned in _RESERVED_TARGETS:
        raise ValueError(f"Refusing to uninstall reserved identity: {cleaned!r}")

    resolved_home = (
        Path(home).expanduser().resolve()
        if home is not None
        else Path(os.environ.get("HOME") or Path.home()).expanduser().resolve()
    )
    if minni_home is not None:
        resolved_minni_home = Path(minni_home).expanduser().resolve()
    elif home is None and os.environ.get("MINNI_HOME", "").strip():
        resolved_minni_home = Path(os.environ["MINNI_HOME"]).expanduser().resolve()
    else:
        resolved_minni_home = (resolved_home / ".minni").resolve()
    resolved_socket = (
        Path(socket_path).expanduser()
        if socket_path is not None
        else (resolved_minni_home / "run" / "minnid.sock")
    )

    norm = normalize_host_target(cleaned)
    norm_host = norm.get("host_id")
    norm_agent = norm.get("agent_id")

    if norm_host is None and norm_agent is None:
        if not _VALID_AGENT_RE.fullmatch(cleaned):
            raise ValueError(f"Unknown or invalid uninstall target: {target!r}")
        vault_probe = resolved_minni_home / f"{cleaned}-vault"
        principal_probe = resolved_minni_home / "principals" / f"{cleaned}.json"
        if not vault_probe.exists() and not principal_probe.exists():
            raise ValueError(f"Unknown uninstall target: {target!r}")
        agent_id = cleaned
    else:
        agent_id = str(norm_agent or norm_host)

    if agent_id in _RESERVED_TARGETS or not _VALID_AGENT_RE.fullmatch(agent_id):
        raise ValueError(f"Refusing to uninstall invalid or reserved agent: {agent_id!r}")

    effective_level = 2 if (purge_personal or level >= 2) else 1
    all_agent_hosts = host_ids_for_agent(agent_id)
    if all_hosts or norm_host is None:
        target_hosts = list(all_agent_hosts)
    else:
        target_hosts = [str(norm_host)]

    wired_doc = _load_wired(resolved_minni_home / "plugin" / "wired.json")
    already_uninstalled = uninstalled_host_ids(wired_doc, home=resolved_home)
    active_siblings = [
        h for h in all_agent_hosts
        if h not in target_hosts and h not in already_uninstalled
    ]

    if effective_level >= 2 and active_siblings:
        raise ValueError(
            f"Cannot run --purge-personal on {cleaned!r} while sibling host(s) "
            f"{', '.join(active_siblings)} still share principal {agent_id!r}. "
            "Pass --all-hosts to detach every sibling host together."
        )

    retire_principal = len(active_siblings) == 0
    vault_dir = _personal_vault_dir(resolved_minni_home, agent_id)

    if effective_level >= 2 and not force:
        non_terminal = _find_non_terminal_plans(vault_dir)
        if non_terminal:
            raise ValueError(
                f"Refusing Level 2 purge of {vault_dir}: active non-terminal plan(s) remain "
                f"({', '.join(non_terminal)}). Complete/archive them or pass --force."
            )

    archive_dest: Path | None = None
    if effective_level >= 2 and archive and not dry_run:
        archive_dest = _archive_personal_state(
            resolved_minni_home, agent_id, vault_dir, target_hosts
        )

    stopped = stop_agent_mcp_processes(
        agent_id,
        host_ids=target_hosts or None,
        home=resolved_home,
        minni_home=resolved_minni_home,
        dry_run=dry_run,
    )

    unwired: list[dict[str, Any]] = []
    for hid in target_hosts:
        res = unwire_host(
            hid,
            home=resolved_home,
            minni_home=resolved_minni_home,
            dry_run=dry_run,
        )
        unwired.append(res)
        mark_host_uninstalled(
            hid,
            level=effective_level,
            home=resolved_home,
            dry_run=dry_run,
        )

    if retire_principal:
        retire_agent_principal(
            agent_id,
            minni_home=resolved_minni_home,
            dry_run=dry_run,
        )

    db_path = resolved_minni_home / "minni.db"
    expired_packets, expired_leases, purged_counts, mark_faiss_dirty = _process_database(
        db_path,
        agent_id=agent_id,
        target_hosts=target_hosts,
        retire_principal=retire_principal,
        effective_level=effective_level,
        vault_dir=vault_dir,
        minni_home=resolved_minni_home,
        dry_run=dry_run,
    )

    removed_paths: list[str] = []
    stripped_principals: list[str] = []
    if effective_level >= 2:
        personal_paths = _collect_level2_personal_paths(
            resolved_minni_home, vault_dir, agent_id, target_hosts
        )
        for p in personal_paths:
            if not dry_run:
                _remove_path(p)
            removed_paths.append(str(p))

        stripped_principals = strip_vault_root_from_principals(
            [vault_dir, vault_dir.resolve()],
            minni_home=resolved_minni_home,
            dry_run=dry_run,
        )
        if mark_faiss_dirty and not dry_run:
            idx_dir = resolved_minni_home / "index"
            idx_dir.mkdir(parents=True, exist_ok=True)
            (idx_dir / "faiss.index.dirty").write_text(f"{_utc_iso()}\n", encoding="utf-8")

    today_refreshed = False
    daemon_reloaded = False
    if not dry_run:
        today_refreshed = _best_effort_today_refresh(resolved_minni_home)
        daemon_reloaded = _best_effort_cache_reload(resolved_socket)

    plat_hint = reinstall_platform_hint(agent_id)
    hint_cmd = f"minni wire {plat_hint}"
    if plat_hint in {"antigravity", "cursor"}:
        hint_cmd = f"propagate.py update-plugin --platform {plat_hint}"

    return UninstallReport(
        target=cleaned,
        agent_id=agent_id,
        hosts=target_hosts,
        level=effective_level,
        dry_run=dry_run,
        principal_retired=retire_principal,
        active_siblings_remaining=active_siblings,
        stopped_processes=stopped,
        unwired_hosts=unwired,
        expired_candidate_packets=expired_packets,
        expired_handoff_leases=expired_leases,
        personal_vault=str(vault_dir),
        archive_path=str(archive_dest) if archive_dest is not None else None,
        removed_paths=removed_paths,
        stripped_principals=stripped_principals,
        purged_db_counts=purged_counts,
        faiss_marked_dirty=mark_faiss_dirty,
        today_refreshed=today_refreshed,
        daemon_reloaded=daemon_reloaded,
        reinstall_hint=hint_cmd,
    )
