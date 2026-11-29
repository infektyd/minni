"""End-to-end tests for built-in two-level Minni agent uninstall.

Covers:
1. Level 1 (`minni uninstall <target>`): unwires host configs while preserving
   unrelated MCP servers and Decision 1 hooks, stops live server lease
   processes, marks wired.json & principals uninstalled, expires open
   `proposed` candidate_packets and `pending` handoff_leases, preserves
   `<agent>-vault` and 100% of shared `.db` tables, and renders cleanly in
   `minni status`.
2. Level 2 (`minni uninstall <target> --purge-personal`): honors `--dry-run`,
   refuses active plans under `wiki/plans/*.md` without `--force`, archives with
   `--archive`, removes personal filesystem state, strips personal vault root
   from sibling principals, purges ONLY personal DB rows, sets `faiss.index.dirty`
   and increments `vector_backends.dirty_seq`, while keeping 100% of shared
   `learnings`, `learnings_fts`, `learning_documents`, `learning_links`, shared
   `vault/` pages, `threads`, `episodic_events`, `contradiction_*`, and terminal
   candidate history.
3. Shared-principal sibling guard (`claude-code` + `claude-desktop`): Level 1
   detaches one host without retiring the shared principal; Level 2 blocks
   without `--all-hosts` and cleans `claudecode-vault` with `--all-hosts`.
4. Cross-agent supersession (`graph_coordinator._plan_updates_action`): does NOT
   auto-supersede a retired agent's active learning; routes to review with
   `target_agent_uninstalled:<agent_id>`.
5. Bulk skips & clean single-target reinstate across `host_discovery`,
   `health.audit_host_propagation_health`, `active_roots`,
   `scripts/check_deployments.py`, and `propagate.py`.
6. Real `minnid` subprocess over UDS (`HF_HUB_OFFLINE=1`): uninstall reloads
   daemon caches, blocks retired-agent RPCs and handoffs loudly (`-32004`),
   and single-target reinstate + `cache_reload` restores access cleanly.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import pytest

from minni.config import MinniConfig
from minni.db import MinniDB
from minni.graph_coordinator import SUPERSEDE_CONFIDENCE, _plan_updates_action
import minni.minni_cli as minni_cli
import minni.principal as principal_mod
from minni.uninstall import run_uninstall
from minni.wire import active_roots, health, wired
from minni.wire.host_discovery import host_decision
from minni.wire.manifest import sha256_file

pytestmark = pytest.mark.gate

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_config(minni_home: Path, db_path: Path | None = None) -> MinniConfig:
    return MinniConfig(
        vault_path=str(minni_home / "vault"),
        db_path=str(db_path or (minni_home / "minni.db")),
        graph_export_dir=str(minni_home / "graphs"),
        faiss_index_path=str(minni_home / "minni_faiss.index"),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    minni_home = home / ".minni"
    home.mkdir(parents=True, exist_ok=True)
    minni_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MINNI_HOME", str(minni_home))
    monkeypatch.setenv("MINNI_DB_PATH", str(minni_home / "minni.db"))
    monkeypatch.setenv("MINNI_VAULT_PATH", str(minni_home / "vault"))
    monkeypatch.setenv("MINNI_GRAPH_DIR", str(minni_home / "graphs"))
    monkeypatch.setenv("MINNI_FAISS_PATH", str(minni_home / "minni_faiss.index"))
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    principal_mod.clear_principal_caches()
    return home, minni_home


def _write_json(path: Path, data: dict, mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if mode is not None:
        os.chmod(path, mode)
    return path


def _record_wire(platform: str, install_root: Path, config_path: Path) -> None:
    wired.upsert_wire(
        wired.WireRecord(
            platform=platform,
            config_path=str(config_path),
            install_root=str(install_root),
            version="0.9.0",
            workspace="ws1",
            wired_at="2026-11-28T00:00:00Z",
        )
    )


def _seed_plugin_current(home: Path, minni_home: Path, version: str = "0.9.0", sha: str = "a" * 40) -> Path:
    plugin_dir = minni_home / "plugin"
    install_root = plugin_dir / f"{version}+git.{sha[:8]}"
    dist_dir = install_root / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "server.js").write_text("// stub server\n", encoding="utf-8")
    (install_root / "package.json").write_text(
        json.dumps({"name": "minni", "version": version}) + "\n",
        encoding="utf-8",
    )
    manifest_doc = {
        "schema": 1,
        "version": f"{version}+git.{sha[:8]}",
        "git_sha": sha,
        "built_at": "2026-11-28T00:00:00Z",
        "node_engine": ">=20",
        "files": {
            "dist/server.js": sha256_file(dist_dir / "server.js"),
            "package.json": sha256_file(install_root / "package.json"),
        },
    }
    _write_json(install_root / "payload-manifest.json", manifest_doc)
    current_link = plugin_dir / "current"
    if current_link.exists() or current_link.is_symlink():
        current_link.unlink()
    current_link.symlink_to(install_root)
    return install_root


def _seed_minni_db(db_path: Path, minni_home: Path, personal_vault: Path) -> sqlite3.Connection:
    MinniDB(_make_config(minni_home, db_path))._get_conn()
    conn = sqlite3.connect(str(db_path))
    now = 1795890000.0

    # Personal vs shared vault documents
    personal_doc_path = str(personal_vault / "notes" / "personal-scratch.md")
    shared_doc_path = str(minni_home / "vault" / "_durable" / "shared-architecture.md")
    conn.execute(
        "INSERT INTO documents (doc_id, path, agent, sigil, last_modified, indexed_at, page_status, privacy_level, layer) "
        "VALUES (101, ?, 'codex', '📖', ?, ?, 'candidate', 'safe', 'personal')",
        (personal_doc_path, now, now),
    )
    conn.execute(
        "INSERT INTO documents (doc_id, path, agent, sigil, last_modified, indexed_at, page_status, privacy_level, layer) "
        "VALUES (201, ?, 'codex', '📖', ?, ?, 'durable', 'safe', 'durable')",
        (shared_doc_path, now, now),
    )
    conn.execute(
        "INSERT INTO vault_fts (doc_id, path, content, agent, sigil) VALUES (?, ?, ?, 'codex', '📖')",
        (101, personal_doc_path, "private scratch token personal_only_marker"),
    )
    conn.execute(
        "INSERT INTO vault_fts (doc_id, path, content, agent, sigil) VALUES (?, ?, ?, 'codex', '📖')",
        (201, shared_doc_path, "shared architectural decision durable_marker"),
    )
    fake_blob = b"\x00" * (384 * 4)
    conn.execute(
        "INSERT INTO chunk_embeddings (doc_id, chunk_index, chunk_text, embedding, model_name, computed_at) "
        "VALUES (101, 0, 'personal chunk', ?, 'test', ?)",
        (fake_blob, now),
    )
    conn.execute(
        "INSERT INTO chunk_embeddings (doc_id, chunk_index, chunk_text, embedding, model_name, computed_at) "
        "VALUES (201, 0, 'shared chunk', ?, 'test', ?)",
        (fake_blob, now),
    )
    conn.execute(
        "INSERT OR IGNORE INTO vector_backends (name, last_synced_chunk_rowid, last_synced_at, vector_count, status, dirty_seq, synced_dirty_seq) "
        "VALUES ('faiss', 2, ?, 2, 'clean', 0, 0)",
        (int(now),),
    )
    # One link touching personal doc 101, one pure shared link (201 -> 201 or self/extra shared doc 202)
    conn.execute(
        "INSERT INTO documents (doc_id, path, agent, sigil, last_modified, indexed_at, page_status, privacy_level, layer) "
        "VALUES (202, ?, 'main', '📖', ?, ?, 'durable', 'safe', 'durable')",
        (str(minni_home / "vault" / "wiki" / "index.md"), now, now),
    )
    conn.execute(
        "INSERT INTO memory_links (source_doc_id, target_doc_id, link_type, weight, created_at) "
        "VALUES (101, 201, 'references', 1.0, ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO memory_links (source_doc_id, target_doc_id, link_type, weight, created_at) "
        "VALUES (201, 202, 'supports', 1.0, ?)",
        (now,),
    )

    # Shared learnings + FTS + learning_documents (on shared doc)
    conn.execute(
        "INSERT INTO learnings (learning_id, agent_id, category, content, confidence, created_at, workspace_id) "
        "VALUES (301, 'codex', 'architecture', 'Codex discovered shared invariant X', 0.95, ?, 'ws1')",
        (now,),
    )
    conn.execute(
        "INSERT INTO learnings (learning_id, agent_id, category, content, confidence, created_at, workspace_id) "
        "VALUES (302, 'main', 'architecture', 'Main refined invariant X', 0.96, ?, 'ws1')",
        (now,),
    )
    conn.execute(
        "INSERT INTO learning_documents (learning_id, doc_id, created_at) VALUES (301, 201, ?)",
        (now,),
    )

    # Threads, thread_doc_links (shared doc), episodic_events, contradictions
    conn.execute(
        "INSERT INTO threads (thread_id, title, created_at, updated_at, agent_count, message_count) "
        "VALUES ('thr-shared', 'Shared investigation', ?, ?, 2, 1)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO thread_doc_links (thread_id, doc_id, similarity, created_at) VALUES ('thr-shared', 201, 0.9, ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO episodic_events (event_id, agent_id, event_type, content, task_id, thread_id, created_at) "
        "VALUES (401, 'codex', 'finding', 'Important historical event by codex', 't1', 'thr-shared', ?)",
        (now,),
    )

    # Personal ephemeral/state rows that SHOULD be purged at Level 2
    conn.execute(
        "INSERT INTO learning_reads (learning_id, agent_id, read_at, source) VALUES (301, 'codex', ?, 'search')",
        (now,),
    )
    conn.execute(
        "INSERT INTO learning_reads (learning_id, agent_id, read_at, source) VALUES (301, 'main', ?, 'search')",
        (now,),
    )
    conn.execute(
        "INSERT INTO thread_delivery_cursors (subscriber_id, plan_id, last_delivered_seq, updated_at) "
        "VALUES ('codex', 'plan-1', 7, '2026-11-28T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO thread_delivery_cursors (subscriber_id, plan_id, last_delivered_seq, updated_at) "
        "VALUES ('main', 'plan-1', 9, '2026-11-28T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO ax_snapshots (agent_id, app_name, tree_json, created_at) VALUES ('codex', 'Term', '{}', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO agent_context (agent_id, doc_id, relevance_score, last_used) VALUES ('codex', 101, 0.8, ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO agent_context (agent_id, doc_id, relevance_score, last_used) VALUES ('codex', 201, 0.7, ?)",
        (now,),
    )

    # Candidate packets (proposed -> expired; accepted -> preserved)
    conn.execute(
        "INSERT INTO candidate_packets (candidate_id, principal, workspace_id, layer, privacy_level, content, status, proposed_at) "
        "VALUES (501, 'codex:sess1', 'ws1', 'personal', 'safe', 'open proposal', 'proposed', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO candidate_packets (candidate_id, principal, workspace_id, layer, privacy_level, content, status, proposed_at, resolved_at, resolved_by) "
        "VALUES (502, 'codex', 'ws1', 'durable', 'safe', 'accepted contribution', 'accepted', ?, ?, 'operator')",
        (now - 100.0, now - 50.0),
    )
    conn.execute(
        "INSERT INTO contradiction_log (id, memory_a_id, memory_b_id, detected_at, resolution_id) "
        "VALUES (1, 301, 302, ?, '502')",
        (now,),
    )
    conn.execute(
        "INSERT INTO contradiction_events (superseded_learning_id, new_learning_id, originating_agent, created_at) "
        "VALUES (301, 302, 'codex', ?)",
        (now,),
    )

    # Handoff leases (pending to codex -> expired; completed -> preserved)
    conn.execute(
        "INSERT INTO handoff_leases (lease_id, from_agent, to_agent, task, status, created_at) "
        "VALUES ('lease-open', 'main', 'codex', 'pending task', 'pending', ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO handoff_leases (lease_id, from_agent, to_agent, task, status, created_at) "
        "VALUES ('lease-done', 'main', 'codex', 'finished task', 'completed', ?)",
        (now,),
    )
    conn.commit()
    return conn


def _uds_rpc(sock_path: Path, method: str, params: dict | None = None) -> dict:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(5.0)
    try:
        sock.connect(str(sock_path))
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params if params is not None else {},
        }
        sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.decode("utf-8").splitlines()[0])
    finally:
        sock.close()


def test_level1_uninstall_detaches_config_stops_process_expires_open_items_preserves_vault_and_shared_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    home, minni_home = _isolate_home(tmp_path, monkeypatch)
    install_root = _seed_plugin_current(home, minni_home)

    # Codex config with both minni and an unrelated MCP server
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        '[mcp_servers.context7]\ncommand = "npx"\nargs = ["-y", "context7"]\n\n'
        '[mcp_servers.minni]\ncommand = "node"\n'
        f'args = ["{install_root / "dist" / "server.js"}"]\n'
        '[mcp_servers.minni.env]\nMINNI_AGENT_ID = "codex"\n',
        encoding="utf-8",
    )
    codex_vault = minni_home / "codex-vault"
    (codex_vault / "notes").mkdir(parents=True, exist_ok=True)
    (codex_vault / "notes" / "keep-at-level1.md").write_text("# Personal note\n", encoding="utf-8")

    # Gemini settings with Minni hook + unrelated Gemini Decision 1 hook
    gemini_settings = _write_json(
        home / ".gemini" / "settings.json",
        {
            "mcpServers": {
                "minni": {"command": "node", "args": [str(install_root / "dist" / "server.js")]},
                "otherTool": {"command": "echo"},
            },
            "hooks": {
                "BeforeTool": [
                    {
                        "matcher": "read_file",
                        "hooks": [{"type": "command", "command": "python3 ~/.gemini/config/hooks/d1-guard.py"}],
                    },
                    {
                        "matcher": "write_file",
                        "hooks": [{"type": "command", "command": "node ~/.minni/plugin/current/hooks/hook.js"}],
                    },
                ]
            },
        },
    )

    _write_json(
        minni_home / "principals" / "local.json",
        {"agent_id": "main", "capabilities": ["*"], "platform_agent_ids": ["codex", "gemini"]},
        mode=0o600,
    )
    _write_json(
        minni_home / "principals" / "codex.json",
        {"agent_id": "codex", "capabilities": ["read", "write"], "allowed_vault_roots": [str(codex_vault)]},
        mode=0o600,
    )
    _record_wire("codex", install_root, codex_cfg)
    _record_wire("gemini", install_root, gemini_settings)

    conn = _seed_minni_db(minni_home / "minni.db", minni_home, codex_vault)
    conn.close()

    # Spawn a fake Minni MCP server subprocess matching lease detection ("server.js" in argv)
    lease_dir = minni_home / "run" / "mcp-servers"
    lease_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", str(install_root / "dist" / "server.js")],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    lease_file = lease_dir / f"codex-{proc.pid}.json"
    _write_json(
        lease_file,
        {"agent_id": "codex", "pid": proc.pid, "realpath": str(install_root / "dist" / "server.js")},
    )

    try:
        report = run_uninstall("codex", level=1, home=home, minni_home=minni_home)
        assert report.level == 1
        assert report.principal_retired is True
        assert report.expired_candidate_packets == 1
        assert report.expired_handoff_leases == 1
        assert any(item["pid"] == proc.pid for item in report.stopped_processes)

        proc.wait(timeout=3.0)
        assert not lease_file.exists()

        # Codex TOML removed minni cleanly but kept unrelated context7 valid TOML
        parsed_codex = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
        assert "minni" not in parsed_codex["mcp_servers"]
        assert "context7" in parsed_codex["mcp_servers"]

        # wired.json + principal reflect uninstalled state
        assert wired.is_host_uninstalled("codex", home=home) is True
        assert principal_mod.is_agent_uninstalled("codex", principals_dir=minni_home / "principals") is True

        # Personal vault and shared DB intact at Level 1
        assert (codex_vault / "notes" / "keep-at-level1.md").is_file()
        chk = sqlite3.connect(str(minni_home / "minni.db"))
        try:
            assert chk.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 3
            assert chk.execute("SELECT COUNT(*) FROM learnings").fetchone()[0] == 2
            c_open = chk.execute(
                "SELECT status, resolution_reason FROM candidate_packets WHERE candidate_id=501"
            ).fetchone()
            assert tuple(c_open) == ("expired", "agent_uninstalled")
            c_acc = chk.execute(
                "SELECT status FROM candidate_packets WHERE candidate_id=502"
            ).fetchone()[0]
            assert c_acc == "accepted"
            l_open = chk.execute(
                "SELECT status FROM handoff_leases WHERE lease_id='lease-open'"
            ).fetchone()[0]
            assert l_open == "expired"
            l_done = chk.execute(
                "SELECT status FROM handoff_leases WHERE lease_id='lease-done'"
            ).fetchone()[0]
            assert l_done == "completed"
        finally:
            chk.close()

        # Unwiring antigravity/gemini keeps Decision 1 hooks intact
        run_uninstall("gemini", level=1, home=home, minni_home=minni_home)
        gdoc = json.loads(gemini_settings.read_text(encoding="utf-8"))
        assert "minni" not in gdoc.get("mcpServers", {})
        assert "otherTool" in gdoc.get("mcpServers", {})
        hook_cmds = [
            h.get("command", "")
            for entry in gdoc.get("hooks", {}).get("BeforeTool", [])
            for h in entry.get("hooks", [])
        ]
        assert any("d1-guard.py" in cmd for cmd in hook_cmds)
        assert not any("hook.js" in cmd for cmd in hook_cmds)

        # `minni status` reports Uninstalled agents when daemon is reachable
        monkeypatch.setattr(
            minni_cli,
            "_rpc",
            lambda _sock, _method, _params=None: {
                "daemon": {"version": "0.9.0", "uptime_seconds": 1, "requests_served": 1},
                "engine": {"db_ok": True, "faiss_ok": True, "stats": {"documents": 3, "learnings": 2, "events": 1}},
            },
        )
        assert minni_cli.main(["status"]) == 0
        out = capsys.readouterr().out
        assert "Uninstalled agents:" in out
        assert "codex" in out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


def test_level2_purge_personal_gates_archives_purges_personal_only_and_preserves_shared_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, minni_home = _isolate_home(tmp_path, monkeypatch)
    install_root = _seed_plugin_current(home, minni_home)

    codex_vault = minni_home / "codex-vault"
    (codex_vault / "notes").mkdir(parents=True, exist_ok=True)
    (codex_vault / "notes" / "personal-scratch.md").write_text("personal scratch\n", encoding="utf-8")
    plan_file = codex_vault / "wiki" / "plans" / "open-work.md"
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text("# Active Plan\nStatus: in_progress\n", encoding="utf-8")

    shared_page = minni_home / "vault" / "_durable" / "shared-architecture.md"
    shared_page.parent.mkdir(parents=True, exist_ok=True)
    shared_page.write_text("# Shared invariant\n", encoding="utf-8")

    (minni_home / "identities" / "codex").mkdir(parents=True, exist_ok=True)
    (minni_home / "identities" / "codex" / "envelope.md").write_text("env\n", encoding="utf-8")
    (minni_home / ".hook-audit-ts").mkdir(parents=True, exist_ok=True)
    (minni_home / ".hook-audit-ts" / "codex__sess1.json").write_text("{}", encoding="utf-8")
    (minni_home / "run" / "pings").mkdir(parents=True, exist_ok=True)
    (minni_home / "run" / "pings" / "codex.json").write_text("{}", encoding="utf-8")
    (minni_home / "_codexwatch").mkdir(parents=True, exist_ok=True)
    (minni_home / "_codexwatch" / "state.txt").write_text("1", encoding="utf-8")

    _write_json(
        minni_home / "principals" / "local.json",
        {"agent_id": "main", "capabilities": ["*"], "platform_agent_ids": ["codex"]},
        mode=0o600,
    )
    _write_json(
        minni_home / "principals" / "codex.json",
        {"agent_id": "codex", "capabilities": ["read", "write"], "allowed_vault_roots": [str(codex_vault)]},
        mode=0o600,
    )
    other_principal = _write_json(
        minni_home / "principals" / "other.json",
        {
            "agent_id": "other",
            "capabilities": ["read"],
            "allowed_vault_roots": [str(codex_vault), str(minni_home / "vault")],
        },
        mode=0o600,
    )
    _record_wire("codex", install_root, home / ".codex" / "config.toml")
    conn = _seed_minni_db(minni_home / "minni.db", minni_home, codex_vault)
    conn.close()

    # 1. Non-terminal active plan blocks Level 2 without --force
    with pytest.raises(ValueError, match="active non-terminal plan"):
        run_uninstall("codex", purge_personal=True, home=home, minni_home=minni_home)

    # 2. --dry-run with --force makes zero mutations
    dry = run_uninstall("codex", purge_personal=True, force=True, dry_run=True, home=home, minni_home=minni_home)
    assert dry.dry_run is True
    assert dry.purged_db_counts["documents"] == 1
    assert codex_vault.is_dir()
    assert plan_file.is_file()
    assert not wired.is_host_uninstalled("codex", home=home)

    # 3. Live Level 2 with --force --archive backs up, removes personal state, preserves shared DB
    res = run_uninstall("codex", purge_personal=True, force=True, archive=True, home=home, minni_home=minni_home)
    assert res.level == 2
    assert res.archive_path is not None and Path(res.archive_path).is_dir()
    assert (Path(res.archive_path) / "codex-vault" / "notes" / "personal-scratch.md").is_file()
    assert not codex_vault.exists()
    assert not (minni_home / "identities" / "codex").exists()
    assert not (minni_home / ".hook-audit-ts" / "codex__sess1.json").exists()
    assert not (minni_home / "run" / "pings" / "codex.json").exists()
    assert not (minni_home / "_codexwatch").exists()
    assert shared_page.is_file()

    # Sibling principal had personal vault root stripped cleanly
    other_doc = json.loads(other_principal.read_text(encoding="utf-8"))
    assert other_doc["allowed_vault_roots"] == [str(minni_home / "vault")]

    # FAISS dirty sentinel + vector_backends.dirty_seq increment
    assert res.faiss_marked_dirty is True
    assert (minni_home / "index" / "faiss.index.dirty").is_file()

    chk = sqlite3.connect(str(minni_home / "minni.db"))
    try:
        # Personal DB state deleted
        assert chk.execute("SELECT COUNT(*) FROM documents WHERE doc_id = 101").fetchone()[0] == 0
        assert chk.execute("SELECT COUNT(*) FROM chunk_embeddings WHERE doc_id = 101").fetchone()[0] == 0
        assert chk.execute("SELECT COUNT(*) FROM vault_fts WHERE doc_id = 101").fetchone()[0] == 0
        assert chk.execute("SELECT COUNT(*) FROM memory_links WHERE source_doc_id = 101").fetchone()[0] == 0
        assert chk.execute("SELECT COUNT(*) FROM learning_reads WHERE agent_id = 'codex'").fetchone()[0] == 0
        assert chk.execute("SELECT COUNT(*) FROM thread_delivery_cursors WHERE subscriber_id = 'codex'").fetchone()[0] == 0
        assert chk.execute("SELECT COUNT(*) FROM ax_snapshots WHERE agent_id = 'codex'").fetchone()[0] == 0
        assert chk.execute("SELECT COUNT(*) FROM agent_context WHERE agent_id = 'codex'").fetchone()[0] == 0

        # Shared DB state 100% preserved (including codex attribution!)
        assert chk.execute("SELECT COUNT(*) FROM documents WHERE doc_id IN (201, 202)").fetchone()[0] == 2
        assert chk.execute("SELECT COUNT(*) FROM chunk_embeddings WHERE doc_id = 201").fetchone()[0] == 1
        assert chk.execute("SELECT COUNT(*) FROM memory_links WHERE source_doc_id = 201 AND target_doc_id = 202").fetchone()[0] == 1
        assert chk.execute("SELECT agent_id FROM learnings WHERE learning_id = 301").fetchone()[0] == "codex"
        assert chk.execute("SELECT COUNT(*) FROM learnings_fts WHERE learning_id = 301").fetchone()[0] == 1
        assert chk.execute("SELECT COUNT(*) FROM learning_documents WHERE learning_id = 301").fetchone()[0] == 1
        assert chk.execute("SELECT COUNT(*) FROM threads WHERE thread_id = 'thr-shared'").fetchone()[0] == 1
        assert chk.execute("SELECT COUNT(*) FROM thread_doc_links WHERE thread_id = 'thr-shared'").fetchone()[0] == 1
        assert chk.execute("SELECT COUNT(*) FROM episodic_events WHERE agent_id = 'codex'").fetchone()[0] == 1
        assert chk.execute("SELECT COUNT(*) FROM contradiction_log").fetchone()[0] == 1
        assert chk.execute("SELECT COUNT(*) FROM contradiction_events").fetchone()[0] == 1
        assert chk.execute("SELECT COUNT(*) FROM learning_reads WHERE agent_id = 'main'").fetchone()[0] == 1
        assert chk.execute("SELECT COUNT(*) FROM thread_delivery_cursors WHERE subscriber_id = 'main'").fetchone()[0] == 1
        dirty_seq = chk.execute("SELECT dirty_seq FROM vector_backends WHERE name = 'faiss'").fetchone()[0]
        assert int(dirty_seq) >= 1
    finally:
        chk.close()


def test_shared_principal_sibling_guard_claude_code_and_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, minni_home = _isolate_home(tmp_path, monkeypatch)
    install_root = _seed_plugin_current(home, minni_home)

    claude_vault = minni_home / "claudecode-vault"
    (claude_vault / "notes").mkdir(parents=True, exist_ok=True)
    (claude_vault / "notes" / "shared.md").write_text("# Claude shared note\n", encoding="utf-8")

    claude_json = _write_json(
        home / ".claude.json",
        {"mcpServers": {"minni": {"command": "node", "args": [str(install_root / "dist" / "server.js")]}}},
    )
    desktop_json = _write_json(
        home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
        {"mcpServers": {"minni": {"command": "node", "args": [str(install_root / "dist" / "server.js")]}}},
    )
    _write_json(
        minni_home / "principals" / "local.json",
        {"agent_id": "main", "capabilities": ["*"], "platform_agent_ids": ["claude-code"]},
        mode=0o600,
    )
    _write_json(
        minni_home / "principals" / "claude-code.json",
        {"agent_id": "claude-code", "capabilities": ["read", "write"], "allowed_vault_roots": [str(claude_vault)]},
        mode=0o600,
    )
    _record_wire("claude-code", install_root, claude_json)
    _record_wire("claude-desktop", install_root, desktop_json)

    # Level 1 on claude-code keeps sibling claude-desktop and shared principal active
    r1 = run_uninstall("claude-code", level=1, home=home, minni_home=minni_home)
    assert r1.principal_retired is False
    assert "claude-desktop" in r1.active_siblings_remaining
    assert "minni" not in json.loads(claude_json.read_text(encoding="utf-8")).get("mcpServers", {})
    assert "minni" in json.loads(desktop_json.read_text(encoding="utf-8")).get("mcpServers", {})
    assert principal_mod.is_agent_uninstalled("claude-code", principals_dir=minni_home / "principals") is False

    # Level 2 on claude-code without --all-hosts refuses because claude-desktop is active
    with pytest.raises(ValueError, match="--all-hosts"):
        run_uninstall("claude-code", purge_personal=True, home=home, minni_home=minni_home)

    # Level 2 with --all-hosts detaches claude-desktop too, retires principal, and removes claudecode-vault
    r2 = run_uninstall("claude-code", purge_personal=True, all_hosts=True, home=home, minni_home=minni_home)
    assert r2.principal_retired is True
    assert r2.active_siblings_remaining == []
    assert "minni" not in json.loads(desktop_json.read_text(encoding="utf-8")).get("mcpServers", {})
    assert principal_mod.is_agent_uninstalled("claude-code", principals_dir=minni_home / "principals") is True
    assert not claude_vault.exists()


def test_graph_coordinator_blocks_auto_supersession_of_uninstalled_agent():
    supersede_ids, target_lid, reason = _plan_updates_action(
        label="updates",
        direction="forward",
        confidence=max(SUPERSEDE_CONFIDENCE, 0.98),
        new_agent_id="main",
        new_learning_id=999,
        target_state={
            "doc": {
                "memory_kind": "learning",
                "page_type": "learning",
                "privacy_level": "safe",
                "page_status": "durable",
            },
            "members": [
                {
                    "learning_id": 301,
                    "agent_id": "codex",
                    "superseded_by": None,
                    "status": "active",
                }
            ],
        },
        uninstalled_agents={"codex"},
    )
    assert supersede_ids == ()
    assert target_lid == 301
    assert reason == "target_agent_uninstalled:codex"


def test_bulk_updates_skip_and_single_reinstall_reinstates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, minni_home = _isolate_home(tmp_path, monkeypatch)
    install_root = _seed_plugin_current(home, minni_home)

    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        '[mcp_servers.minni]\ncommand = "node"\n'
        f'args = ["{install_root / "dist" / "server.js"}"]\n',
        encoding="utf-8",
    )
    _write_json(
        minni_home / "principals" / "local.json",
        {"agent_id": "main", "capabilities": ["*"], "platform_agent_ids": ["codex"]},
        mode=0o600,
    )
    _write_json(
        minni_home / "principals" / "codex.json",
        {"agent_id": "codex", "capabilities": ["read", "write"], "allowed_vault_roots": [str(minni_home / "codex-vault")]},
        mode=0o600,
    )
    _record_wire("codex", install_root, home / ".codex" / "config.toml")
    run_uninstall("codex", level=1, home=home, minni_home=minni_home)

    # Bulk discovery must skip retired host rather than silently reinstating it
    bulk_dec = host_decision("codex", bulk=True, home=home)
    assert bulk_dec["eligible"] is False
    assert bulk_dec["status"] == "skipped"
    assert "uninstalled" in bulk_dec["reason"].lower()

    # Active wire roots exclude uninstalled codex
    roots, plats = active_roots.active_wire_plugin_state(home)
    assert "codex" not in plats
    assert install_root.resolve() not in roots

    # Unified propagation health does not count retired codex as drifted
    rep = health.audit_host_propagation_health(home=home)
    assert "codex" not in rep.drifted_surfaces

    # scripts/check_deployments.py notes retired host without flagging a problem
    spec = importlib.util.spec_from_file_location(
        "check_deployments_mod", REPO_ROOT / "scripts" / "check_deployments.py"
    )
    assert spec is not None and spec.loader is not None
    chk_mod = importlib.util.module_from_spec(spec)
    sys.modules["check_deployments_mod"] = chk_mod
    spec.loader.exec_module(chk_mod)
    problems, notes = chk_mod.check_wire_launch_bindings(home)
    assert problems == []
    assert any("uninstalled" in n and "codex" in n for n in notes)

    # Explicit single-target reinstate restores host and principal cleanly
    wired.reinstate_host("codex", home=home)
    principal_mod.reinstate_agent_principal("codex", principals_dir=minni_home / "principals")
    assert wired.is_host_uninstalled("codex", home=home) is False
    assert principal_mod.is_agent_uninstalled("codex", principals_dir=minni_home / "principals") is False


def test_real_minnid_uds_uninstall_blocks_rpcs_and_reinstall_reloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, minni_home = _isolate_home(tmp_path, monkeypatch)
    install_root = _seed_plugin_current(home, minni_home)
    codex_vault = minni_home / "codex-vault"
    codex_vault.mkdir(parents=True, exist_ok=True)

    _write_json(
        minni_home / "principals" / "local.json",
        {"agent_id": "main", "capabilities": ["*"], "platform_agent_ids": ["codex"]},
        mode=0o600,
    )
    _write_json(
        minni_home / "principals" / "codex.json",
        {
            "agent_id": "codex",
            "capabilities": ["read", "write", "handoff"],
            "allowed_vault_roots": [str(codex_vault)],
        },
        mode=0o600,
    )
    _write_json(
        minni_home / "principals" / "gemini.json",
        {
            "agent_id": "gemini",
            "capabilities": ["read", "write", "handoff"],
            "allowed_vault_roots": [str(minni_home / "gemini-vault")],
        },
        mode=0o600,
    )
    _record_wire("codex", install_root, home / ".codex" / "config.toml")
    MinniDB(_make_config(minni_home))._get_conn()

    # Keep AF_UNIX socket path short (<95 bytes on macOS)
    run_dir = Path(tempfile.mkdtemp(prefix="mnu-", dir="/tmp"))
    os.chmod(run_dir, 0o700)
    sock_path = run_dir / "m.sock"

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["HOME"] = str(home)
    env["MINNI_HOME"] = str(minni_home)
    env["MINNI_DB_PATH"] = str(minni_home / "minni.db")
    env["MINNI_VAULT_PATH"] = str(minni_home / "vault")
    env["MINNI_GRAPH_DIR"] = str(minni_home / "graphs")
    env["MINNI_FAISS_PATH"] = str(minni_home / "minni_faiss.index")
    env["HF_HOME"] = str(tmp_path / "hf")
    env["HF_HUB_OFFLINE"] = "1"
    for loop_flag in (
        "MINNI_AFM_LOOP",
        "MINNI_VAULT_WATCH",
        "MINNI_DECAY",
        "MINNI_BACKFILL",
        "MINNI_WORKER_WRITE_DRAIN",
        "MINNI_WARMUP",
        "MINNI_FOOTPRINT_WATCHDOG",
    ):
        env[loop_flag] = "off"

    proc = subprocess.Popen(
        [sys.executable, "-m", "minni.minnid", "--socket", str(sock_path)],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError(f"minnid exited early: {proc.stderr.read()}")
            if sock_path.exists():
                try:
                    pong = _uds_rpc(sock_path, "ping")
                    if "result" in pong:
                        ready = True
                        break
                except OSError:
                    pass
            time.sleep(0.1)
        assert ready, "real minnid did not bind UDS socket in time"

        # Before uninstall, codex RPC works
        before = _uds_rpc(sock_path, "list_events", {"agent_id": "codex", "limit": 5})
        assert "result" in before, before

        # Uninstall codex against the live daemon UDS socket
        rep = run_uninstall("codex", level=1, home=home, minni_home=minni_home, socket_path=sock_path)
        assert rep.daemon_reloaded is True

        # Live daemon must reject codex RPCs and handoffs naming `minni wire codex`
        denied = _uds_rpc(sock_path, "list_events", {"agent_id": "codex", "limit": 5})
        assert "error" in denied
        assert denied["error"]["code"] == -32004
        assert "uninstalled" in denied["error"]["message"].lower()
        assert "minni wire codex" in denied["error"]["message"]

        handoff_denied = _uds_rpc(
            sock_path,
            "daemon.handoff",
            {"from_agent": "gemini", "to_agent": "codex", "task": "blocked"},
        )
        assert "error" in handoff_denied
        assert handoff_denied["error"]["code"] == -32004
        assert "uninstalled" in handoff_denied["error"]["message"].lower()

        # Clean single-target reinstate + cache_reload restores codex RPCs
        wired.reinstate_host("codex", home=home)
        principal_mod.reinstate_agent_principal("codex", principals_dir=minni_home / "principals")
        reloaded = _uds_rpc(sock_path, "cache_reload", {})
        assert "result" in reloaded, reloaded

        after = _uds_rpc(sock_path, "list_events", {"agent_id": "codex", "limit": 5})
        assert "result" in after, after
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        shutil.rmtree(run_dir, ignore_errors=True)


def test_non_template_principal_reinstall_and_wired_only_bulk_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home, minni_home = _isolate_home(tmp_path, monkeypatch)
    _seed_plugin_current(home, minni_home)

    # 1) Non-template principal (`muse`, absent from AGENT_VAULT_DIRS) preserves custom grants
    muse_vault = minni_home / "muse-vault"
    custom_shared = minni_home / "custom-shared"
    muse_vault.mkdir(parents=True, exist_ok=True)
    custom_shared.mkdir(parents=True, exist_ok=True)

    _write_json(
        minni_home / "principals" / "local.json",
        {"agent_id": "main", "capabilities": ["*"], "platform_agent_ids": ["muse"]},
        mode=0o600,
    )
    muse_json = _write_json(
        minni_home / "principals" / "muse.json",
        {
            "agent_id": "muse",
            "capabilities": ["read", "write", "handoff"],
            "allowed_vault_roots": [str(muse_vault), str(custom_shared)],
            "auto_accept_own": True,
        },
        mode=0o600,
    )

    rep = run_uninstall("muse", level=1, home=home, minni_home=minni_home)
    assert rep.principal_retired is True
    retired = principal_mod.resolve_effective_principal(
        supplied_agent_id="muse", principals_dir=minni_home / "principals"
    )
    assert retired.deny_reason == "agent_uninstalled"
    assert retired.capabilities == []

    pres = principal_mod.reinstate_agent_principal("muse", principals_dir=minni_home / "principals")
    assert pres["changed"] is True
    restored = principal_mod.resolve_effective_principal(
        supplied_agent_id="muse", principals_dir=minni_home / "principals"
    )
    assert restored.deny_reason is None
    assert sorted(restored.capabilities) == ["handoff", "read", "write"]
    assert restored.auto_accept_own is True
    raw_muse = json.loads(muse_json.read_text(encoding="utf-8"))
    assert "status" not in raw_muse
    assert "_uninstalled_restore" not in raw_muse
    assert raw_muse["allowed_vault_roots"] == [str(muse_vault), str(custom_shared)]

    # 2) `wired.json`-only uninstall (no local.json entry) still skips bulk host discovery
    home2 = tmp_path / "home2"
    minni_home2 = home2 / ".minni"
    home2.mkdir(parents=True, exist_ok=True)
    minni_home2.mkdir(parents=True, exist_ok=True)
    codex_cfg2 = home2 / ".codex" / "config.toml"
    codex_cfg2.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg2.write_text("[mcp_servers.other]\ncommand = 'echo'\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home2))
    monkeypatch.setenv("MINNI_HOME", str(minni_home2))
    wired.mark_host_uninstalled("codex", level=1, home=home2)
    assert wired.is_host_uninstalled("codex", home=home2) is True
    dec = host_decision("codex", bulk=True, home=home2)
    assert dec["eligible"] is False
    assert dec["status"] == "skipped"
    assert "uninstalled" in dec["reason"].lower()
