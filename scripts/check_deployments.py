#!/usr/bin/env python3
"""Report which deployed Minni plugin builds are stale.

The plugin build is copied into every agent runtime that uses it. A copy that
drifts behind source does not fail -- it just quietly runs old behavior, and
nothing in the system reveals it. Two instances found 2026-07-27: four runtime
installs two days behind a committed fix (so the fix was live nowhere), and the
wheel payload three weeks behind.

Two things are checked, because a deployment is more than its dist/:

  dist/       compared by dist/build-manifest.json (written by
              plugins/minni/scripts/emit_build_manifest.mjs) against source HEAD.
  everything  hooks/, commands/, skills/ and the five plugin-manifest dirs,
  else        compared file-by-file against plugins/minni/.

That second half is new as of 2026-08-01 and it is the whole point. dist/ is the
only subtree anyone symlinks; hooks/, skills/, commands/ and the manifest dirs
are real copies in every deployment. This script used to see a symlinked dist/,
conclude the deployment "cannot drift by construction", and skip it -- while
four of those same deployments were running hooks.json files that differed from
source. LINKED is now a fact about dist/, not a verdict on the deployment.

    python3 scripts/check_deployments.py           # report
    python3 scripts/check_deployments.py --strict  # exit 1 if anything is off

A deployment with no manifest predates this check. That is reported as UNKNOWN
rather than passed over: unknown vintage is the condition this exists to end.
Likewise a file that cannot be read is reported as UNREADABLE and counts against
the deployment -- it is never assumed to match.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(os.environ.get("MINNI_CHECK_DEPLOYMENTS_REPO_ROOT") or Path(__file__).resolve().parent.parent)
SOURCE_ROOT = REPO_ROOT / "plugins" / "minni"
SOURCE_DIST = SOURCE_ROOT / "dist"

# Deployment roots, as globs relative to $HOME. Each should resolve to a dist/.
# ~/.minni/plugin/*/dist is the wire-managed tree. It is what Claude Code now
# loads hooks, skills and commands from (installed_plugins.json points at it), so
# leaving it out would make the one deployment this check exists to watch the
# only one it could not see.
DEPLOYMENT_GLOBS = [
    ".minni/plugin/*/dist",
    ".claude/plugins/cache/minni/minni/*/dist",
    ".codex/plugins/cache/minni/minni/*/dist",
    ".config/kilo/plugins/minni/dist",
    ".agents/plugins/*inni*/dist",
]

# Cursor's local plugin install. Kept as a separate append rather than folded
# into the list above only to keep this file mergeable with in-flight work that
# is extending the same list. It is a full real copy that ships no
# build-manifest at all, so it reports UNKNOWN vintage -- which is the point:
# until 2026-08-01 it was not discovered here at all.
DEPLOYMENT_GLOBS.append(".cursor/plugins/local/minni/dist")

# Deployments inside the repo itself.
REPO_DEPLOYMENTS = ["src/minni/plugin_payload/dist"]

# Subtrees copied verbatim into every deployment. These are what the runtimes
# actually execute and read; none of them is ever symlinked.
COMPARED_SUBTREES = (
    "hooks",
    "commands",
    "skills",
    ".claude-plugin",
    ".codex-plugin",
    ".cursor-plugin",
    ".kilocode-plugin",
    ".gemini-plugin",
)

# Not compared, with the reason, so the gap is stated rather than silent:
#   .mcp.json    materialized per host (absolute paths, per-agent MINNI_AGENT_ID
#                and vault), so it is a template output, not a copy.
#   node_modules/src/tests/scripts  build inputs, not runtime surface.
NOT_COMPARED = {
    ".mcp.json": "host-materialized (absolute paths + per-agent env), not a copy"
                 " — but its agent stamp and recorded paths ARE validated",
    ".gemini-plugin/gemini-extension.json": (
        "host-materialized (per-host MCP args + env rendered by container sync), not a copy"
        " — but its agent stamp and recorded paths ARE validated"
    ),
}

# D14 (#234): which MINNI_AGENT_ID stamps are legitimate for each deployment
# root. The live finding was a shared agents-tree deployment stamped
# `agent=cursor`: anything keying off that stamp attributes activity to the
# wrong agent, and nothing reported it. None = skip the agent check (the wire
# tree at ~/.minni/plugin is shared: whichever platform wired last stamped it).
EXPECTED_AGENT_STAMPS: list[tuple[str, frozenset[str] | None]] = [
    (".minni/plugin/", None),
    (".claude/plugins/cache/", frozenset({"claude-code"})),
    (".codex/plugins/cache/", frozenset({"codex"})),
    (".config/kilo/", frozenset({"kilocode"})),
    (".agents/plugins/", frozenset({"gemini", "grok-build"})),
    (".cursor/", frozenset({"cursor"})),
]

# .mcp.json env keys whose values are filesystem paths a runtime will execute
# or load; a recorded path that does not exist is a dead deployment pointer.
# (MINNI_VAULT_PATH is deliberately absent: vaults are created lazily.)
PATH_ENV_KEYS = ("MINNI_AFM_NATIVE_HELPER",)


def _expected_agents(rel_root: str) -> frozenset[str] | None:
    for prefix, agents in EXPECTED_AGENT_STAMPS:
        if rel_root.startswith(prefix):
            return agents
    return None


def _validate_mcp_server_entry(
    entry: dict,
    *,
    source_label: str,
    expected: frozenset[str] | None,
    require_abs_cwd: bool = False,
) -> list[str]:
    problems: list[str] = []
    env_raw = entry.get("env")
    if env_raw is None:
        env: dict = {}
    elif not isinstance(env_raw, dict):
        problems.append(f"{source_label} env is not an object")
        env = {}
    else:
        env = env_raw
    agent = env.get("MINNI_AGENT_ID")
    if expected is not None:
        if not agent:
            # A wiped/partial config is as wrong as a cross-stamped one: the
            # server would run with no identity, or inherit one ambiently.
            problems.append(
                f"{source_label} has a minni entry but no MINNI_AGENT_ID stamp "
                f"(expected one of {sorted(expected)})"
            )
        elif agent not in expected:
            problems.append(
                f"{source_label} agent stamp {agent!r} is wrong for this root "
                f"(expected one of {sorted(expected)})"
            )

    dead: list[str] = []
    for arg in entry.get("args") or []:
        if isinstance(arg, str) and os.path.isabs(arg) and not Path(arg).exists():
            dead.append(f"args: {arg}")
    cwd = entry.get("cwd")
    if isinstance(cwd, str) and cwd:
        if (not require_abs_cwd or os.path.isabs(cwd)) and not Path(cwd).is_dir():
            dead.append(f"cwd: {cwd}")
    for key in PATH_ENV_KEYS:
        val = env.get(key)
        if not isinstance(val, str) or not val:
            continue
        # Match wire/propagate _filter_dead_afm_helper: expanduser + is_file
        # (bare exists() misses ~ and treats a directory as live).
        p = Path(val).expanduser()
        if key == "MINNI_AFM_NATIVE_HELPER":
            if not p.is_file():
                dead.append(f"env {key}: {val}")
        elif not p.exists():
            dead.append(f"env {key}: {val}")
    problems.extend(f"{source_label} dead path — {entry_}" for entry_ in dead)
    return problems


def check_gemini_extension_config(root: Path, home: Path) -> list[str]:
    """Validate a deployment's .gemini-plugin/gemini-extension.json stamp and recorded paths."""
    _ = home
    rel_label = ".gemini-plugin/gemini-extension.json"
    gem = root / ".gemini-plugin" / "gemini-extension.json"
    if not gem.is_file():
        return []
    try:
        data = json.loads(gem.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{rel_label} unreadable/unparseable: {type(exc).__name__}: {exc}"]
    if not isinstance(data, dict):
        return [f"{rel_label} is not a JSON object"]
    mcp_servers = data.get("mcpServers")
    entry = mcp_servers.get("minni") if isinstance(mcp_servers, dict) else None
    expected = frozenset({"gemini"})
    problems: list[str] = []
    if isinstance(entry, dict):
        problems.extend(
            _validate_mcp_server_entry(
                entry,
                source_label=rel_label,
                expected=expected,
                require_abs_cwd=True,
            )
        )
    elif mcp_servers is not None:
        problems.append(f"{rel_label} missing mcpServers.minni object")
    if "env" in data:
        top_env = data.get("env")
        if not isinstance(top_env, dict):
            msg = f"{rel_label} env is not an object"
            if msg not in problems:
                problems.append(msg)
        else:
            top_agent = top_env.get("MINNI_AGENT_ID")
            if not top_agent:
                msg = (
                    f"{rel_label} has a minni entry but no MINNI_AGENT_ID stamp "
                    f"(expected one of {sorted(expected)})"
                )
                if msg not in problems:
                    problems.append(msg)
            elif top_agent not in expected:
                msg = (
                    f"{rel_label} agent stamp {top_agent!r} is wrong for this root "
                    f"(expected one of {sorted(expected)})"
                )
                if msg not in problems:
                    problems.append(msg)
    return problems


def check_mcp_config(root: Path, home: Path) -> list[str]:
    """D14 (#234): validate a deployment's .mcp.json and .gemini-plugin/gemini-extension.json stamps and recorded paths.

    Returns problem strings. An unparseable config is a problem (never
    assumed fine); a missing one is not (not every root materializes it).
    """
    problems: list[str] = []
    mcp = root / ".mcp.json"
    if mcp.is_file():
        try:
            data = json.loads(mcp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f".mcp.json unreadable/unparseable: {type(exc).__name__}: {exc}")
        else:
            entry = (data.get("mcpServers") or {}).get("minni") if isinstance(data, dict) else None
            if isinstance(entry, dict):
                try:
                    rel_root = str(root.relative_to(home))
                except ValueError:
                    rel_root = str(root)
                expected = _expected_agents(rel_root + "/")
                problems.extend(
                    _validate_mcp_server_entry(
                        entry,
                        source_label=".mcp.json",
                        expected=expected,
                        require_abs_cwd=False,
                    )
                )
    problems.extend(check_gemini_extension_config(root, home))
    return problems

# Editor/interpreter droppings. Excluded because they are not part of the
# plugin: they are generated on both sides independently and are gitignored.
IGNORED_NAMES = {".DS_Store", "__pycache__", ".pytest_cache", ".ruff_cache"}
IGNORED_SUFFIXES = {".pyc", ".pyo"}

# The version field is owned by scripts/check_versions.py, which compares it
# across repo, pip metadata and every deployment. Comparing it here too would
# report the same drift twice and, worse, drown real content drift in a manifest
# diff that is expected on any wire-installed tree (which stamps its own
# PEP440-local version).
#
# Scoped to the five plugin-manifest files check_versions.py actually reads --
# NOT every ".json" under the compared subtrees. hooks/hooks-cursor.json also
# has a top-level "version" field, but it is Cursor's *hooks schema* version,
# not plugin semver, and check_versions.py never reads it. Stripping it here
# too would re-blind exactly the file this whole slice exists to stop
# under-reporting: a schema-version-only change would digest identically and
# report no drift, with no other check catching it either.
VERSION_NORMALIZED_RELPATHS = {
    "plugin.json",
    "gemini-extension.json",
}


def source_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return "unknown"


def source_dirty() -> bool | None:
    """A matching HEAD does not identify uncommitted build inputs."""
    try:
        return bool(subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=REPO_ROOT, text=True, stderr=subprocess.DEVNULL,
        ).strip())
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def check_wire_launch_bindings(home: Path) -> tuple[list[str], list[str]]:
    """Check recorded active host MCP launch bindings, without exposing config data.

    This does not verify host hook/rule registration, process restart, arbitrary
    launcher scripts, or host-level configuration precedence/overrides.
    """
    _src = Path(__file__).resolve().parent.parent / "src"
    if _src.is_dir() and str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
    from minni.wire.health import audit_host_propagation_health
    from minni.wire.platform import config_root_exists, platform_spec
    from minni.wire.verify import _readback_server_path
    from minni.wire.wired import uninstalled_host_ids

    wired = home / ".minni/plugin/wired.json"
    data: dict = {}
    entries: list = []
    schema_ver = 1
    if wired.exists():
        try:
            data = json.loads(wired.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("wires", []), list):
                raise ValueError("invalid wire record shape")
            entries = data.get("wires", [])
            schema_ver = int(data.get("schema", 1) or 1)
        except (OSError, ValueError, TypeError):
            return ["wired.json unreadable or malformed; host launch bindings unverified"], []

    latest: dict[str, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        platform = str(entry.get("platform") or "")
        # Select before checking payload validity. The active-root helper
        # excludes broken installs; using it here would hide exactly the
        # dangling host launch binding this check needs to report.
        previous = latest.get(platform)
        if previous is None or str(entry.get("wired_at") or "") >= str(previous.get("wired_at") or ""):
            latest[platform] = entry

    problems: list[str] = []
    notes: list[str] = []
    v1_handled_paths: set[str] = set()
    supported = {"toml", "claude-json", "kilo-json", "mcp-json-only", "antigravity"}
    for platform, record in sorted(latest.items()):
        raw_root = record.get("install_root")
        root = Path(raw_root) if isinstance(raw_root, str) and raw_root else Path()
        raw_cfg = record.get("config_path")
        if schema_ver == 1 and isinstance(raw_cfg, str) and raw_cfg and root.name != "current":
            cfg_p = home / raw_cfg[2:] if raw_cfg.startswith("~/") else Path(raw_cfg)
            v1_handled_paths.add(str(cfg_p))
            try:
                v1_handled_paths.add(str(cfg_p.resolve()))
            except OSError:
                pass
        try:
            kind = platform_spec(platform, install_root=str(root), agent="main").config_kind
        except ValueError:
            notes.append(f"{platform}: host launch binding not checked (unsupported platform)")
            continue
        if kind not in supported:
            notes.append(f"{platform}: host launch binding not checked (unsupported adapter)")
            continue
        host_present, _probed = config_root_exists(platform, home=home)
        if not host_present:
            notes.append(f"{platform}: host launch binding not checked (host config root removed)")
            continue
        if not isinstance(raw_root, str) or not raw_root or not root.is_absolute():
            problems.append(f"{platform}: recorded install_root is missing or not absolute")
            continue
        if not root.is_dir():
            problems.append(f"{platform}: recorded install_root directory is missing")
            continue
        if not (root / "payload-manifest.json").is_file():
            problems.append(f"{platform}: recorded install_root has no payload manifest")
            continue
        raw_path = record.get("config_path")
        if not isinstance(raw_path, str) or not raw_path:
            problems.append(f"{platform}: active wire has no recorded config_path")
            continue
        config_path = home / raw_path[2:] if raw_path.startswith("~/") else Path(raw_path)
        if not config_path.is_absolute():
            problems.append(f"{platform}: recorded config_path is not absolute")
            continue
        if not config_path.is_file():
            problems.append(f"{platform}: recorded host config is missing or unreadable")
            continue
        try:
            text = config_path.read_text(encoding="utf-8")
            config = tomllib.loads(text) if kind == "toml" else json.loads(text)
            container = "mcp_servers" if kind == "toml" else ("mcp" if kind == "kilo-json" else "mcpServers")
            entry = config.get(container, {}).get("minni")
            if not isinstance(entry, dict):
                problems.append(f"{platform}: recorded host config has no Minni MCP entry")
                continue
            if entry.get("enabled") is False or entry.get("disabled") is True:
                problems.append(f"{platform}: host Minni MCP entry is disabled")
            if kind == "kilo-json":
                command = entry.get("command")
                if not isinstance(command, list) or len(command) != 2:
                    problems.append(f"{platform}: unsupported MCP command array")
                    continue
                launcher, server = command
                launch_kind = entry.get("type", "local")
                valid_type = launch_kind == "local"
            else:
                launcher = entry.get("command")
                args = entry.get("args")
                if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                    problems.append(f"{platform}: malformed MCP argument list")
                    continue
                # Match the existing Antigravity writer's optional wrapper.
                if kind == "antigravity" and isinstance(launcher, str) and Path(launcher).name == "mcp-env-run":
                    if not Path(launcher).is_absolute() or not Path(launcher).is_file():
                        problems.append(f"{platform}: MCP wrapper path is missing or not absolute")
                        continue
                    if len(args) != 2 or args[0] != "node":
                        problems.append(f"{platform}: unsupported MCP wrapper arguments")
                        continue
                    launcher, server = args
                elif len(args) == 1:
                    server = args[0]
                else:
                    problems.append(f"{platform}: unsupported MCP argument layout")
                    continue
                valid_type = entry.get("type", "stdio") == "stdio" and not entry.get("url")
            if not isinstance(launcher, str) or Path(launcher).name not in {"node", "nodejs"} or not valid_type:
                problems.append(f"{platform}: unsupported MCP launch command or transport")
                continue
            if Path(launcher).is_absolute() and not Path(launcher).is_file():
                problems.append(f"{platform}: MCP executable path is missing")
                continue
            if not isinstance(server, str) or not Path(server).is_absolute():
                problems.append(f"{platform}: MCP server path is not absolute")
                continue
            stamped = _readback_server_path(config_path, kind)
            expected = root / "dist/server.js"
            if not expected.is_file():
                problems.append(f"{platform}: recorded install_root has no server entrypoint")
            elif stamped is None or Path(stamped).resolve() != expected.resolve():
                problems.append(f"{platform}: host MCP server differs from recorded install_root")
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError):
            # Parser errors may embed credential-bearing source lines. Only
            # report the category; never print the exception or config values.
            problems.append(f"{platform}: host config is malformed or unreadable")

    already_reported_hosts = {p.split(":", 1)[0] for p in problems if ":" in p}
    if "grok" in already_reported_hosts:
        already_reported_hosts.add("grok-build")

    health = audit_host_propagation_health(home=home)
    for surf in health.drifted_surfaces:
        host_id = str(surf.get("host") or "")
        if host_id in already_reported_hosts:
            continue
        spath = str(surf.get("path") or "")
        reasons = [
            r.split(":", 1)[0] if r.startswith("unreadable_or_corrupt") else r
            for r in (surf.get("reasons") or [])
        ]
        if reasons:
            problems.append(
                f"{host_id}: host propagation drift at {spath} ({', '.join(reasons)})"
            )
    for ref in health.uncatalogued_refs:
        problems.append(
            f"uncatalogued: {ref.get('path')} ({ref.get('reason')})"
        )
    if health.running_stale_servers:
        from minni.wire.gc import format_restart_host_apps_notice

        notice = format_restart_host_apps_notice(health.running_stale_servers)
        notes.append(notice)
        for srv in health.running_stale_servers:
            notes.append(
                f"running_stale_server: host={srv.get('host')} "
                f"pid={srv.get('pid')} version={srv.get('version') or srv.get('loaded_version')}"
            )

    for host_id in sorted(uninstalled_host_ids(wired_data=data, home=home)):
        if host_id not in latest:
            notes.append(f"{host_id}: host launch binding skipped (host uninstalled)")

    if not wired.exists() and not problems:
        return [], ["host launch bindings not checked: no wired.json records"]
    return problems, notes


def _home() -> Path:
    override = os.environ.get("MINNI_CHECK_DEPLOYMENTS_HOME")
    return Path(override) if override else Path.home()


def _active_wire_plugin_state(home: Path) -> tuple[set[Path], set[str]]:
    """Live wire install roots + platforms under ~/.minni/plugin.

    Shared with check_versions + deploy honesty (``minni.wire.active_roots``):
    latest ``wired_at`` per platform; root must be a dir with
    ``payload-manifest.json``; ``current`` only when no usable wire records.
    Platforms scope marketplace-cache skip per surface.
    """
    # Prefer the checkout's src/ so scripts run against the tree under test
    # even when a different editable install is on sys.path.
    _src = Path(__file__).resolve().parent.parent / "src"
    if _src.is_dir() and str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
    from minni.wire.active_roots import active_wire_plugin_state

    return active_wire_plugin_state(home)


def _active_wire_plugin_roots(home: Path) -> set[Path]:
    """Live wire install roots (latest per platform)."""
    roots, _platforms = _active_wire_plugin_state(home)
    return roots


def _is_plugin_current_dist(dist: Path, home: Path) -> bool:
    """True for ~/.minni/plugin/current/dist (unresolved path shape)."""
    try:
        logical = dist if not dist.is_absolute() else dist
        plugin = home / ".minni" / "plugin"
        # dist is .../plugin/current/dist — do not resolve current (symlink).
        return (
            logical.name == "dist"
            and logical.parent.name == "current"
            and logical.parent.parent.resolve() == plugin.resolve()
        )
    except (OSError, ValueError):
        return False


def _is_versioned_wire_plugin_dist(dist: Path, home: Path) -> bool:
    """True for ~/.minni/plugin/<version>/dist (not current/cache)."""
    try:
        rel = dist.resolve().relative_to((home / ".minni" / "plugin").resolve())
    except (OSError, ValueError):
        return False
    return (
        len(rel.parts) == 2
        and rel.parts[1] == "dist"
        and rel.parts[0] not in {"current", "cache"}
    )


def _marketplace_cache_platform(dist: Path, home: Path) -> str | None:
    """Return the platform that owns this wire-superseded legacy dist, or None.

    Claude marketplace cache → claude-code; Codex marketplace cache → codex;
    Kilo plugins tree → kilocode (wire owns MCP at ~/.minni/plugin/<ver>).
    """
    try:
        rel = str(dist.resolve().relative_to(home.resolve()))
    except (OSError, ValueError):
        rel = str(dist)
    if rel.startswith(".claude/plugins/cache/"):
        return "claude-code"
    if rel.startswith(".codex/plugins/cache/"):
        return "codex"
    # Pre-wire Kilo install root; wire-primary points kilo.json at ~/.minni/plugin.
    if rel.startswith(".config/kilo/plugins/"):
        return "kilocode"
    return None


def _is_legacy_marketplace_cache_dist(dist: Path, home: Path) -> bool:
    """Claude/Codex marketplace cache dists (path shape only)."""
    return _marketplace_cache_platform(dist, home) is not None


def discover() -> list[Path]:
    home = _home()
    found: list[Path] = []
    for pattern in DEPLOYMENT_GLOBS:
        found.extend(sorted(home.glob(pattern)))
    # Day-to-day sync-root must not gate on a leftover `make stage-payload`
    # tree under src/minni/plugin_payload/ (release artifact, not a live
    # host surface). Set MINNI_CHECK_DEPLOYMENTS_SKIP_REPO=1 from update_root.
    skip_repo = os.environ.get("MINNI_CHECK_DEPLOYMENTS_SKIP_REPO", "").strip() in {
        "1", "true", "yes",
    }
    if not skip_repo:
        for rel in REPO_DEPLOYMENTS:
            p = REPO_ROOT / rel
            if p.is_dir():
                found.append(p)
    return found


def discover_active() -> tuple[list[Path], list[str]]:
    """(dists to judge, skip notes).

    Historical wire version dirs and wire-superseded marketplace cache trees
    become notes only — they must not fail ``--strict`` / sync-root after a
    successful wire-primary redeploy.
    """
    home = _home()
    active, active_platforms = _active_wire_plugin_state(home)
    try:
        from minni.wire.wired import uninstalled_host_ids

        uninstalled = uninstalled_host_ids(home=home)
    except Exception:
        uninstalled = set()
    kept: list[Path] = []
    notes: list[str] = []
    for dist in discover():
        label = str(dist.parent).replace(str(home), "~")
        try:
            rel_home = str(dist.resolve().relative_to(home.resolve()))
        except (OSError, ValueError):
            rel_home = str(dist)
        if (
            (rel_home.startswith(".cursor/") and "cursor" in uninstalled)
            or (rel_home.startswith(".claude/plugins/cache/") and "claude-code" in uninstalled)
            or (rel_home.startswith(".codex/plugins/cache/") and "codex" in uninstalled)
            or (rel_home.startswith(".config/kilo/") and "kilocode" in uninstalled)
            or (rel_home.startswith(".agents/plugins/") and {"antigravity", "grok-build"} <= uninstalled)
        ):
            notes.append(f"{label}: skipped (host uninstalled)")
            continue
        # Versioned wire trees only when they are live active roots. Empty
        # active (post-retire wires:[]) must skip *all* historical dirs —
        # not re-judge them just because nothing else is live.
        if _is_versioned_wire_plugin_dist(dist, home):
            root = dist.parent.resolve()
            if root not in active:
                notes.append(
                    f"{label}: skipped (not an active wire install; "
                    "historical version dir)"
                )
                continue
        # Release-era ~/.minni/plugin/current is not moved by --from-repo local
        # installs. Always skip the logical current path: live payload is
        # judged via the versioned root when active (wired or pre-wire
        # fallback); empty active after retirement leaves nothing to manage.
        if _is_plugin_current_dist(dist, home):
            notes.append(
                f"{label}: skipped (legacy plugin/current; "
                "wire-primary — not managed by sync-root)"
            )
            continue
        # Skip marketplace caches only for platforms that have an active wire
        # record. Host-global skip would silence a still-live Codex cache when
        # only claude-code is wire-active (mid-migration).
        cache_plat = _marketplace_cache_platform(dist, home)
        if cache_plat is not None and cache_plat in active_platforms:
            notes.append(
                f"{label}: skipped (legacy marketplace cache for {cache_plat}; "
                "wire-primary — not managed by sync-root)"
            )
            continue
        kept.append(dist)
    return kept, notes


def read_manifest(dist: Path) -> dict | None:
    f = dist / "build-manifest.json"
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _ignored(rel: Path) -> bool:
    if any(part in IGNORED_NAMES for part in rel.parts):
        return True
    return rel.suffix in IGNORED_SUFFIXES


def _digest(path: Path, rel: Path) -> str:
    """Content hash, with the version field and H17 sanitizer normalized out of plugin manifests.

    ``rel`` is the path within the compared subtree (e.g. ``plugin.json`` for
    ``.claude-plugin/plugin.json``), which is what scopes the strip to the
    manifest files by name -- not to every ``.json`` under the subtree, which
    would also strip hooks/hooks-cursor.json's unrelated schema-version field.
    """
    _src = Path(__file__).resolve().parent.parent / "src"
    if _src.is_dir() and str(_src) not in sys.path:
        sys.path.insert(0, str(_src))
    from minni.wire.install import (
        SANITIZED_PLUGIN_MANIFEST_RELPATHS,
        sanitize_plugin_manifest_dict,
    )

    data = path.read_bytes()
    if rel.parent == Path(".") and rel.name in VERSION_NORMALIZED_RELPATHS:
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        else:
            if isinstance(parsed, dict):
                subtree_rel = f"{path.parent.name}/{rel.as_posix()}"
                in_sanitized = subtree_rel in SANITIZED_PLUGIN_MANIFEST_RELPATHS
                if in_sanitized:
                    parsed, _ = sanitize_plugin_manifest_dict(parsed)
                if "version" in parsed or in_sanitized:
                    parsed = {k: v for k, v in parsed.items() if k != "version"}
                    data = json.dumps(parsed, sort_keys=True).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _hash_tree(root: Path) -> tuple[dict[str, str], list[str]]:
    """(relpath -> digest, unreadable relpaths). Missing root yields ({}, [])."""
    digests: dict[str, str] = {}
    unreadable: list[str] = []
    if not root.is_dir():
        return digests, unreadable
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if _ignored(rel):
            continue
        if rel.as_posix() in NOT_COMPARED or f"{root.name}/{rel.as_posix()}" in NOT_COMPARED:
            continue
        if not path.is_file():
            continue
        try:
            digests[str(rel)] = _digest(path, rel)
        except OSError as exc:
            unreadable.append(f"{rel} ({type(exc).__name__})")
    return digests, unreadable


def hash_source() -> dict[str, tuple[dict[str, str], list[str]]]:
    """Hash every compared subtree under source once, shared across deployments."""
    return {sub: _hash_tree(SOURCE_ROOT / sub) for sub in COMPARED_SUBTREES}


def compare_content(
    deployment_root: Path, source: dict[str, tuple[dict[str, str], list[str]]]
) -> tuple[list[str], list[str]]:
    """(drifted 'subtree/relpath' entries, unreadable entries).

    Only files unreadable *on the deployment side* count against the
    deployment: a source file this tool cannot read is a defect in the tool or
    the checkout it is running from, not evidence that the deployment itself
    has drifted, and charging it to every deployment in the same run would
    make an unrelated deployment fail for a fault that is not its own. Source
    unreadability is surfaced once, separately, by the caller.
    """
    drifted: list[str] = []
    unreadable: list[str] = []
    for sub in COMPARED_SUBTREES:
        src, _src_bad = source[sub]
        dep, dep_bad = _hash_tree(deployment_root / sub)
        unreadable.extend(f"{sub}/{e}" for e in dep_bad)
        if not src and not dep:
            continue
        for rel in sorted(set(src) | set(dep)):
            if src.get(rel) != dep.get(rel):
                if rel not in dep:
                    drifted.append(f"{sub}/{rel} (missing)")
                elif rel not in src:
                    drifted.append(f"{sub}/{rel} (extra)")
                else:
                    drifted.append(f"{sub}/{rel}")
    return drifted, unreadable


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true", help="exit 1 if any deployment is stale, drifted or unknown")
    ap.add_argument("--show", type=int, default=6, help="max drifted files listed per deployment (0 = all)")
    args = ap.parse_args(argv)

    head = source_sha()
    print(f"source HEAD: {head[:8]}  ({REPO_ROOT})")
    dirty_source = source_dirty()
    if dirty_source:
        print("SOURCE DIRTY: uncommitted files are not identified by source HEAD")
    elif dirty_source is None:
        print("NOTE  source worktree state unavailable (no Git provenance check)")
    print(f"content compared: {', '.join(COMPARED_SUBTREES)}")
    for name, why in NOT_COMPARED.items():
        print(f"not compared: {name} — {why}")
    print(
        "version field normalized out of: "
        + ", ".join(sorted(VERSION_NORMALIZED_RELPATHS))
        + " — owned by scripts/check_versions.py"
    )
    print()

    source = hash_source()
    source_bad = [
        f"{sub}/{e}" for sub, (_digests, bad) in source.items() for e in bad
    ]
    if source_bad:
        print("SOURCE UNREADABLE (tool/checkout defect, not a deployment fault):")
        for e in source_bad:
            print(f"      {e}")
        print()

    home = _home()
    rows: list[tuple[str, str, str]] = []
    details: list[tuple[str, list[str]]] = []
    stale = unknown = drifted_count = unreadable_count = 0
    worktree_linked = badconfig_count = dirty_builds = 0
    host_problems, host_notes = check_wire_launch_bindings(home)
    for note in host_notes:
        print(f"NOTE  {note}")
    for problem in host_problems:
        print(f"HOSTCONFIG  {problem}")
    print("Host launch scope: recorded MCP bindings only; hooks, rules, overrides and running processes are not checked.")
    dists, skip_notes = discover_active()
    for note in skip_notes:
        print(f"NOTE  {note}")
    if skip_notes:
        print()
    for dist in dists:
        root = dist.parent
        label = str(root).replace(str(home), "~")

        # dist/ vintage. D14 (#234): a dist symlinked at the repo WORKING TREE
        # is a deployment defect, not a neutral fact — the runtime executes
        # whatever uncommitted state the working tree holds, so the deployed
        # surface has no reproducible version and a `git stash` changes live
        # behavior. (This used to print a reassuring "LINKED".) A symlink to an
        # installed, manifest-carrying artifact is fine and judged by its
        # manifest like any copy.
        is_worktree_link = False
        if dist.is_symlink():
            target = dist.resolve()
            # Only the live plugins/minni/dist working tree is WORKTREE — a
            # symlink into some other path under the repo (e.g. a frozen
            # release-artifacts/.../dist) is a reproducible artifact and is
            # judged by its manifest like any copy. Prefix-matching the whole
            # repo over-fired on those.
            source_dist = SOURCE_DIST.resolve()
            same_as_source = target == source_dist
            if not same_as_source:
                try:
                    same_as_source = target.samefile(source_dist)
                except OSError:
                    same_as_source = False
            if same_as_source:
                rows.append((
                    "WORKTREE",
                    "dist -> repo working tree (executes uncommitted state)",
                    label,
                ))
                worktree_linked += 1
                is_worktree_link = True
            dist = target
        if not is_worktree_link:
            m = read_manifest(dist)
            if m is None:
                rows.append(("UNKNOWN", "dist: no manifest", label))
                unknown += 1
            else:
                sha = str(m.get("git_sha", "unknown"))
                dirty = " +dirty" if m.get("git_dirty") else ""
                built = str(m.get("built_at", "?"))
                if dirty:
                    rows.append(("DIRTY", "dist built from uncommitted inputs", label))
                    dirty_builds += 1
                elif sha == head:
                    rows.append(("OK", f"dist {sha[:8]}{dirty}", label))
                else:
                    rows.append(("STALE", f"dist {sha[:8]}{dirty} built {built}", label))
                    stale += 1

        config_problems = check_mcp_config(root, home)
        if config_problems:
            badconfig_count += 1
            rows.append(("BADCONFIG", f"{len(config_problems)} config problem(s)", label))
            details.append((f"{label} (.mcp.json)", config_problems))

        drift, bad = compare_content(root, source)
        if bad:
            unreadable_count += 1
            rows.append(("UNREADABLE", f"{len(bad)} file(s) unreadable", label))
            details.append((f"{label} (unreadable)", bad))
        if drift:
            drifted_count += 1
            rows.append(("DRIFT", f"{len(drift)} file(s) differ", label))
            details.append((label, drift))

    width = max((len(r[1]) for r in rows), default=0)
    for status, detail, label in rows:
        print(f"  {status:<10} {detail:<{width}}  {label}")

    if details:
        print()
        for label, files in details:
            shown = files if args.show <= 0 else files[: args.show]
            print(f"  {label}:")
            for f in shown:
                print(f"      {f}")
            if len(files) > len(shown):
                print(f"      ... and {len(files) - len(shown)} more (--show 0 for all)")

    print()
    roots = len({r[2] for r in rows})
    if not rows:
        print("No deployments discovered.")
    else:
        print(
            f"{roots} deployment(s): {stale} stale dist, {drifted_count} with content drift, "
            f"{unknown} unknown vintage, {unreadable_count} partly unreadable, "
            f"{worktree_linked} dist symlinked at the working tree, "
            f"{badconfig_count} with .mcp.json problems, "
            f"{dirty_builds} dirty build(s), {len(host_problems)} host binding problem(s)."
        )
    failed = (
        stale or unknown or drifted_count or unreadable_count or source_bad
        or worktree_linked or badconfig_count or dirty_source or dirty_builds or host_problems
    )
    if failed:
        print("\nRefresh with: make stage-payload  (payload)  /  npm run build  (source dist)")
        print("Content drift is a propagation problem, not a build one: re-run the installer")
        print("(minni wire / propagate.py) so hooks, skills, commands and manifests are recopied.")
        if worktree_linked:
            print("A WORKTREE dist executes uncommitted state and has no reproducible version:")
            print("replace the symlink with a built artifact (minni wire / propagate.py).")
    return 1 if args.strict and failed else 0


if __name__ == "__main__":
    sys.exit(main())
