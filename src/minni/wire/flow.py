"""Orchestrate minni wire for one or more platforms."""

from __future__ import annotations

import importlib.resources
import json as _json
import shutil
import socket as _socket
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from minni.wire.claude_plugin import (
    ClaudePluginError,
    claude_adopt_pending,
    ensure_claude_marketplace,
    follow_claude_desktop,
    register_claude_plugin,
)
from minni.wire.from_repo import build_from_repo, self_check_manifest
from minni.wire.gc import run_gc
from minni.wire.host_discovery import host_decision
from minni.wire.kilo import _is_managed_bridge, install_kilo_bridge
from minni.wire.install import (
    HashMismatchError,
    InstallError,
    install_payload,
)
from minni.wire.manifest import (
    PayloadManifest,
    package_version,
    verify_manifest_hashes,
)
from minni.wire.output import PlatformResult, WireOutput
from minni.wire.paths import is_safe_version_segment, plugin_base
from minni.wire.platform import (
    GEMINI_PROVISIONAL_REASON,
    GEMINI_SKIP_WARNING,
    PlatformSpec,
    expand_platforms,
    platform_spec,
)
from minni.wire.preflight import preflight_platform
from minni.wire.verify import run_verify
from minni.wire.wired import (
    is_host_uninstalled,
    make_record,
    reinstate_host,
    upsert_wire,
)
from minni.wire.writers import (
    bootstrap_vault,
    load_json,
    mcp_json,
    native_afm_env,
    update_antigravity_config,
    update_agy_plugin_hooks,
    update_claude_config,
    update_kilo_config,
    update_toml_mcp_config,
    validate_codex_env,
    vault_for,
    write_json,
)


class WireError(Exception):
    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@contextmanager
def payload_tree(
    *,
    from_repo: Path | None,
    use_version: str | None,
) -> Iterator[tuple[Path, PayloadManifest, bool]]:
    """Yield (payload_root, manifest, is_ephemeral)."""
    if use_version:
        if not is_safe_version_segment(use_version):
            raise WireError(
                f"invalid --use-version {use_version!r}",
                exit_code=2,
            )
        root = plugin_base() / use_version
        manifest_path = root / "payload-manifest.json"
        if not root.is_dir():
            raise WireError(f"version dir not found: {root}", exit_code=2)
        if not manifest_path.is_file():
            raise WireError(
                f"missing payload-manifest.json in {root}",
                exit_code=2,
            )
        manifest = PayloadManifest.load(manifest_path)
        if not is_safe_version_segment(manifest.version):
            raise WireError(
                f"manifest version {manifest.version!r} is not a valid version segment",
                exit_code=2,
            )
        if manifest.version != use_version:
            raise WireError(
                f"manifest version {manifest.version!r} != --use-version {use_version!r}",
                exit_code=2,
            )
        yield root, manifest, False
        return

    if from_repo is not None:
        try:
            tmp, manifest = build_from_repo(from_repo)
        except ValueError as exc:
            raise WireError(str(exc), exit_code=2) from exc
        try:
            self_check_manifest(manifest)
            if not is_safe_version_segment(manifest.version):
                raise WireError(
                    f"payload version {manifest.version!r} is not a valid version segment",
                    exit_code=2,
                )
            yield tmp, manifest, True
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return

    ref = importlib.resources.files("minni") / "plugin_payload"
    manifest_ref = ref / "payload-manifest.json"
    try:
        manifest_ref.open("r")
    except (FileNotFoundError, TypeError, OSError):
        raise WireError(
            "no bundled plugin payload in this install; use "
            "`--from-repo ~/Projects/Minni` (requires Node) or install a released wheel",
            exit_code=2,
        ) from None

    with importlib.resources.as_file(ref) as payload_root:
        manifest = PayloadManifest.load(payload_root / "payload-manifest.json")
        if not is_safe_version_segment(manifest.version):
            raise WireError(
                f"payload version {manifest.version!r} is not a valid version segment",
                exit_code=2,
            )
        pkg_ver = package_version()
        if manifest.version != pkg_ver:
            raise WireError(
                f"payload version {manifest.version!r} != installed package {pkg_ver!r}",
                exit_code=2,
            )
        yield payload_root, manifest, False


def _wire_platform(
    spec: PlatformSpec,
    install_root: Path,
    version: str,
    *,
    socket: Path,
    workspace: Path | None,
    repo_root: Path | None,
    explicit_workspace: bool,
    dry_run: bool,
    mcp_root: Path | None = None,
    dynamic_workspace: bool = False,
    bulk: bool = False,
) -> tuple[Path | None, dict[str, object]]:
    server_path = install_root / "dist" / "server.js"
    agent = spec.agent
    vault = bootstrap_vault(agent) if not dry_run else vault_for(agent)
    afm_env = native_afm_env(repo_root)
    stamp_workspace = workspace if spec.platform == "codex" else workspace or Path.home() / "Projects" / "Minni"
    extras: dict[str, object] = {}

    mcp_target = (mcp_root or install_root) / ".mcp.json"
    pbase = plugin_base()
    try:
        is_shared_plugin_root = (
            mcp_root is None
            and spec.config_kind != "mcp-json-only"
            and (
                install_root.resolve() == pbase.resolve()
                or pbase.resolve() in install_root.resolve().parents
            )
        )
    except OSError:
        is_shared_plugin_root = False

    pre_doc: dict = {}
    pre_mcp_env: dict = {}
    if not is_shared_plugin_root and mcp_target.exists():
        try:
            pre_doc = load_json(mcp_target)
            pre_mcp_env = (
                pre_doc.get("mcpServers", {}).get("minni", {}).get("env", {}) or {}
            )
        except Exception as exc:
            # D10 twin for JSON: refuse before rewrite so a corrupt surface
            # is left byte-identical (wire must not silently drop env / other
            # servers). Callers map ValueError → platform "failed".
            raise ValueError(
                f"cannot parse existing .mcp.json at {mcp_target}: {exc}. "
                "Refusing to rewrite mcpServers.minni — the surface's "
                "preserved env (and any sibling MCP servers) would be "
                "silently dropped. Fix or remove the file, then re-run."
            ) from exc

    # D10 for host TOML: parse before any surface write (mcp.json or host
    # config). Propagate already preflights before copy_tree; wire must not
    # rewrite install_root/.mcp.json and then fail on corrupt host TOML.
    if (
        not dry_run
        and spec.config_kind == "toml"
        and spec.config_path is not None
        and Path(spec.config_path).expanduser().is_file()
    ):
        import tomllib

        host_toml = Path(spec.config_path).expanduser()
        try:
            host_config = tomllib.loads(host_toml.read_text(encoding="utf-8"))
            if spec.platform == "codex":
                validate_codex_env(host_config.get("mcp_servers", {}).get("minni", {}).get("env", {}))
        except Exception as exc:
            raise ValueError(
                f"cannot parse existing host TOML at {host_toml}: {exc}. "
                "Refusing to rewrite surface config — host MCP env would "
                "be left broken after a partial write. Fix or remove the "
                "file, then re-run."
            ) from exc

    previous_agent = pre_mcp_env.get("MINNI_AGENT_ID") or pre_mcp_env.get("MINNI_CODEX_AGENT_ID")
    if spec.platform == "codex" and previous_agent and previous_agent != "codex":
        # This version root can have been stamped by another host in `wire
        # all`. Its workspace is not an existing Codex workspace preference.
        pre_mcp_env = {key: value for key, value in pre_mcp_env.items()
                       if key not in {"MINNI_WORKSPACE_ID", "MINNI_CODEX_WORKSPACE_ID"}}

    if not dry_run:
        if is_shared_plugin_root:
            # §4.1 #1 (N2): shared payload under ~/.minni/plugin/<version>/ omits .mcp.json
            if mcp_target.exists() or mcp_target.is_symlink():
                mcp_target.unlink(missing_ok=True)
        else:
            generated = mcp_json(
                server_path, agent, vault, socket, stamp_workspace,
                pre_existing_env=pre_mcp_env,
                explicit_workspace=explicit_workspace,
                dynamic_workspace=dynamic_workspace,
                afm_env=afm_env,
            )
            # Merge into the existing document: only the minni entry is ours;
            # unrelated MCP servers and top-level keys must survive a wire.
            merged = dict(pre_doc) if isinstance(pre_doc, dict) else {}
            servers = merged.get("mcpServers")
            if not isinstance(servers, dict):
                servers = {}
            servers = dict(servers)
            servers["minni"] = generated["mcpServers"]["minni"]
            merged["mcpServers"] = servers
            write_json(mcp_target, merged)

    config_path: Path | None = spec.config_path
    kind = spec.config_kind

    if kind == "gemini-provisional":
        return None, {"reason": GEMINI_PROVISIONAL_REASON}

    if kind == "mcp-json-only":
        config_path = mcp_target
        return config_path, extras

    if not dry_run:
        if kind == "toml" and config_path is not None:
            update_toml_mcp_config(
                config_path, server_path, agent, vault, socket, stamp_workspace,
                explicit_workspace=explicit_workspace, afm_env=afm_env,
                dynamic_workspace=dynamic_workspace,
            )
        elif kind == "claude-json":
            config_path = update_claude_config(
                server_path, agent, vault, socket, stamp_workspace, afm_env,
            )
        elif kind == "kilo-json":
            bridge = Path.home() / ".config/kilo/plugin/minni.js"
            if bulk:
                try:
                    bridge_managed = (
                        bridge.is_file() and not bridge.is_symlink()
                        and _is_managed_bridge(bridge.read_bytes())
                    )
                except OSError:
                    # stat-then-read race: an existing but unreadable bridge
                    # (mode 000, ACL, foreign-user HOME) must fall into the
                    # designed graceful path below — MCP binding refreshed,
                    # bridge reported unmanaged — instead of failing the whole
                    # platform before its binding is refreshed.
                    bridge_managed = False
                refresh_bridge = bridge_managed
            else:
                refresh_bridge = True
            if refresh_bridge:
                config_path, extras["kilo_bridge"] = install_kilo_bridge(
                    install_root, agent, vault, socket, stamp_workspace, afm_env,
                )
            else:
                config_path = update_kilo_config(
                    server_path, agent, vault, socket, stamp_workspace, afm_env,
                )
                extras["kilo_bridge"] = {
                    "installed": False, "host_delivery": "not_verified",
                    "reason": "Native bridge not managed; explicit wire kilocode required",
                }
        elif kind == "antigravity":
            extras["antigravity"] = update_antigravity_config(
                install_root, agent, vault, socket, stamp_workspace, afm_env,
                # Bulk refresh must not activate views the operator never
                # enabled; explicit `wire antigravity` keeps full-surface write.
                existing_only=bulk,
            )
            extras["agy_hooks"] = update_agy_plugin_hooks(install_root)
            views_written = extras["antigravity"].get("views_written", [])
            if views_written:
                config_path = Path(views_written[0])
            else:
                config_path = Path("~/.gemini/config/mcp_config.json").expanduser()

    return config_path, extras


def run_wire(args) -> int:
    out = WireOutput()
    dry_run = bool(args.dry_run)
    verify_payload = bool(args.verify_payload)
    stdin_is_tty = sys.stdin.isatty()
    prune_flag = None
    if args.prune:
        prune_flag = True
    elif args.no_prune:
        prune_flag = False

    try:
        platforms, warnings = expand_platforms(args.platform)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        out.status = "failed"
        out.results.append(PlatformResult("?", "failed", reason=str(exc)))
        print(json_preflight(out))
        return 2

    for plat, warn in warnings:
        print(f"[wire] warning: {warn}", file=sys.stderr)
        out.results.append(
            PlatformResult(plat, "skipped", reason=warn),
        )

    # Generic / mandatory args — exit 2 before filesystem changes
    plat_arg = canonical_platform(args.platform)
    dynamic_workspace = bool(getattr(args, "dynamic_workspace", False))
    if dynamic_workspace and (plat_arg != "codex" or args.workspace is not None):
        return _exit2("--dynamic-workspace requires platform codex and cannot be combined with --workspace")
    if plat_arg == "generic":
        if not args.install_root:
            return _exit2("generic wire requires --install-root")
        if not args.agent:
            return _exit2(
                "generic wire requires --agent so it cannot inherit another agent's vault",
            )

    # Read-only intent/presence gate precedes payload builds and all mutation.
    bulk = plat_arg == "all"
    eligible_platforms = []
    host_decisions = {}
    for platform in platforms:
        if any(result.platform == platform for result in out.results):
            continue
        decision = host_decision(platform, bulk=bulk)
        host_decisions[platform] = decision
        if decision["eligible"]:
            eligible_platforms.append(platform)
        else:
            out.results.append(PlatformResult(
                platform, decision["status"], reason=decision["reason"],
                extra={"host": decision["host"]},
            ))
    platforms = eligible_platforms
    if not platforms:
        out.finalize_status(dry_run=dry_run)
        return out.emit()

    from minni.wire.preflight import check_node  # patched in tests
    ok, node_msg = check_node()
    if not ok:
        print(node_msg, file=sys.stderr)
        return _exit2(node_msg)

    use_version = args.use_version
    # Resolve here, not just inside build_from_repo: repo_root flows into
    # native_afm_env(), and a relative --from-repo (".") would stamp a relative
    # MINNI_AFM_NATIVE_HELPER into configs — broken the moment the host
    # launches the installed server from its own cwd.
    from_repo = Path(args.from_repo).expanduser().resolve() if args.from_repo else None
    repo_root = from_repo or Path.cwd()

    try:
        with payload_tree(from_repo=from_repo, use_version=use_version) as (
            payload_root, manifest, ephemeral,
        ):
            version = manifest.version
            out.payload_version = version

            if verify_payload and use_version:
                errors = verify_manifest_hashes(
                    manifest,
                    plugin_base() / use_version,
                )
                if errors:
                    raise WireError("; ".join(errors))

            install_root = plugin_base() / version
            out.install_root = str(install_root)

            already_cutover_wires: dict[str, dict] = {}
            if use_version is None:
                if verify_payload:
                    errors = verify_manifest_hashes(manifest, payload_root)
                    if errors:
                        raise WireError("; ".join(errors[:5]))

                if not dry_run:
                    try:
                        result = install_payload(
                            payload_root,
                            version,
                            manifest,
                            force_reinstall=args.force_reinstall,
                            dry_run=False,
                            update_current=True,
                        )
                        install_root = result.install_root
                        out.install_root = str(install_root)
                    except HashMismatchError as exc:
                        raise WireError(str(exc)) from exc
                    except InstallError as exc:
                        raise WireError(str(exc)) from exc
                    if (
                        result.skipped
                        and not args.install_root
                        and args.workspace is None
                        and not dynamic_workspace
                    ):
                        try:
                            from minni.wire.health import audit_host_propagation_health
                            from minni.wire.wired import _load_wired

                            wdoc = _load_wired(plugin_base() / "wired.json")
                            if (
                                isinstance(wdoc, dict)
                                and wdoc.get("schema_version") == 2
                                and wdoc.get("active_version") == version
                                and (plugin_base() / "current").is_symlink()
                            ):
                                health = audit_host_propagation_health(
                                    home=Path.home(),
                                    expected_git_sha=manifest.git_sha,
                                )
                                if (
                                    health.current_valid
                                    and not health.drifted_surfaces
                                    and not health.uncatalogued_refs
                                ):
                                    for w in wdoc.get("wires", []):
                                        if (
                                            isinstance(w, dict)
                                            and w.get("status") != "uninstalled"
                                            and not is_host_uninstalled(str(w.get("platform") or ""), wdoc)
                                            and w.get("install_root") == str(install_root)
                                            and w.get("version") == version
                                            and w.get("platform")
                                        ):
                                            already_cutover_wires[str(w["platform"])] = w
                        except Exception:
                            already_cutover_wires = {}
                else:
                    install_payload(
                        payload_root, version, manifest,
                        force_reinstall=args.force_reinstall,
                        dry_run=True,
                    )

            socket = Path(args.socket).expanduser()
            workspace = Path(args.workspace).expanduser() if args.workspace else None
            explicit_workspace = args.workspace is not None

            for platform in platforms:
                if any(r.platform == platform for r in out.results):
                    continue
                try:
                    spec = platform_spec(
                        platform,
                        install_root=args.install_root,
                        agent=args.agent,
                    )
                except ValueError as exc:
                    out.results.append(
                        PlatformResult(platform, "failed", reason=str(exc)),
                    )
                    continue

                if spec.config_kind == "gemini-provisional":
                    print(
                        f"[wire] {GEMINI_PROVISIONAL_REASON}",
                        file=sys.stderr,
                    )
                    out.results.append(
                        PlatformResult(
                            platform, "skipped", reason=GEMINI_PROVISIONAL_REASON,
                        ),
                    )
                    continue

                plat_errors = preflight_platform(platform)
                if plat_errors:
                    out.results.append(PlatformResult(
                        platform, "failed", reason="; ".join(plat_errors),
                        extra={"host": host_decisions[platform]["host"]},
                    ))
                    continue

                if platform in already_cutover_wires:
                    wrec = already_cutover_wires[platform]
                    cfg_str = str(wrec.get("config_path") or "")
                    if cfg_str and Path(cfg_str).is_file():
                        out.results.append(PlatformResult(
                            platform, "wired",
                            config_path=cfg_str,
                            server_path=str(install_root / "dist" / "server.js"),
                            agent=spec.agent,
                            workspace=wrec.get("workspace"),
                            verify={
                                "handshake": True,
                                "hook_dry_run": True,
                                "config_readback": True,
                            },
                            extra={"host": host_decisions[platform]["host"]},
                        ))
                        continue

                mcp_root = None
                if args.install_root:
                    mcp_root = Path(args.install_root).expanduser()
                try:
                    config_path, extras = _wire_platform(
                        spec, install_root, version,
                        socket=socket,
                        workspace=workspace,
                        repo_root=repo_root if from_repo else None,
                        explicit_workspace=explicit_workspace,
                        dynamic_workspace=dynamic_workspace,
                        dry_run=dry_run,
                        mcp_root=mcp_root,
                        bulk=bulk,
                    )
                except Exception as exc:
                    out.results.append(
                        PlatformResult(platform, "failed", reason=str(exc)),
                    )
                    continue

                extras["host"] = host_decisions[platform]["host"]

                # D11 (#232): the antigravity surface only fully participates
                # when its agy hook plugin actually registered. Reporting
                # "wired" with a failed registration buried in extras claimed a
                # surface that would never fire a hook. An absent agy CLI is
                # different: the MCP views were genuinely wired, so the result
                # stays "wired" with the hook gap NAMED in the primary reason
                # field rather than buried.
                hook_gap_reason: str | None = None
                agy_hooks = extras.get("agy_hooks")
                if isinstance(agy_hooks, dict) and agy_hooks.get("installed") is False:
                    agy_reason = str(agy_hooks.get("reason", "unknown"))
                    # Prefer structured error_class from update_agy_plugin_hooks;
                    # do not classify by substring (a real registration failure
                    # can mention "path" in nested tool text).
                    missing_cli = agy_hooks.get("error_class") == "missing_cli"
                    if missing_cli:
                        hook_gap_reason = (
                            f"wired WITHOUT agy hooks: {agy_reason} — lifecycle "
                            "hooks will not fire until agy is installed and "
                            "`minni wire antigravity` is re-run"
                        )
                    else:
                        # MCP views already rewritten — record the install root
                        # so GC / honesty still protect the live payload even
                        # though hook registration failed (D11 half-state).
                        if not dry_run:
                            try:
                                upsert_wire(
                                    make_record(
                                        platform,
                                        config_path or install_root / ".mcp.json",
                                        install_root,
                                        version,
                                        str(workspace) if workspace else None,
                                    ),
                                    dry_run=False,
                                )
                            except Exception as rec_exc:  # never hide the fail
                                extras["wired_record_error"] = (
                                    f"{type(rec_exc).__name__}: {rec_exc}"
                                )
                        out.results.append(PlatformResult(
                            platform, "failed",
                            config_path=str(config_path) if config_path else None,
                            server_path=str(install_root / "dist" / "server.js"),
                            agent=spec.agent,
                            workspace=str(workspace) if workspace else None,
                            reason=(
                                f"agy hook registration failed: {agy_reason} "
                                "(MCP views/configs were already updated; "
                                "install root recorded for GC protection; "
                                "re-run `minni wire antigravity` once resolved)"
                            ),
                            extra=extras,
                        ))
                        continue

                server_path = str(install_root / "dist" / "server.js")
                verify = None
                if not dry_run:
                    vr = run_verify(
                        install_root, spec.hook_entry, config_path, spec.config_kind,
                    )
                    verify = {
                        "handshake": vr.handshake,
                        "hook_dry_run": vr.hook_dry_run,
                        "config_readback": vr.config_readback,
                    }
                    if not all(verify.values()):
                        out.results.append(PlatformResult(
                            platform, "failed",
                            config_path=str(config_path) if config_path else None,
                            server_path=server_path,
                            agent=spec.agent,
                            workspace=str(workspace) if workspace else None,
                            verify=verify,
                            reason="verification failed",
                            extra=extras,
                        ))
                        continue

                    record = make_record(
                        platform,
                        config_path or install_root / ".mcp.json",
                        install_root,
                        version,
                        str(workspace) if workspace else None,
                    )
                    upsert_wire(record, dry_run=False)
                    if not bulk:
                        reinstated = False
                        h_re = reinstate_host(platform, dry_run=False)
                        reinstated = bool(h_re.get("changed")) or reinstated
                        try:
                            from minni.principal import reinstate_agent_principal

                            p_re = reinstate_agent_principal(spec.agent)
                            reinstated = bool(p_re.get("changed")) or reinstated
                        except Exception:
                            pass
                        if reinstated:
                            extras["reinstated"] = True
                        if socket.exists():
                            try:
                                _sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
                                _sock.settimeout(2.0)
                                _sock.connect(str(socket))
                                _sock.sendall(
                                    (_json.dumps({"jsonrpc": "2.0", "id": 1, "method": "cache_reload", "params": {}}) + "\n").encode("utf-8")
                                )
                                _sock.recv(4096)
                                _sock.close()
                            except OSError:
                                pass

                # Claude Code reads hooks/skills/commands from the installPath in
                # its plugin registry, so wiring the MCP server alone leaves that
                # surface pointing wherever it last pointed. Registered only after
                # verification passed and wired.json already protects the tree —
                # never on a path that would leave a live registration behind for
                # a payload we could not verify.
                if spec.platform == "claude-code":
                    plugin_registered = False
                    try:
                        extras["claude_plugin"] = register_claude_plugin(
                            install_root, version,
                            git_sha=manifest.git_sha, dry_run=dry_run,
                        )
                        plugin_registered = True
                        # Claude Code >= 2.1.282 refuses to load minni@minni
                        # when the `minni` marketplace cannot be resolved, so
                        # the registration is only half the job.
                        extras["claude_marketplace"] = ensure_claude_marketplace(
                            install_root, version, dry_run=dry_run,
                        )
                    except ClaudePluginError as exc:
                        # The MCP config and wired.json already moved above, so
                        # `failed` alone would tell an operator (or automation
                        # keying on it) that nothing changed. Say which half
                        # landed.
                        if plugin_registered:
                            extras["wired_but_marketplace_unconfigured"] = not dry_run
                            failure = "marketplace setup failed"
                        else:
                            extras["wired_but_plugin_unregistered"] = not dry_run
                            failure = "plugin registration failed"
                        out.results.append(PlatformResult(
                            platform, "failed",
                            config_path=str(config_path) if config_path else None,
                            server_path=server_path,
                            agent=spec.agent,
                            workspace=str(workspace) if workspace else None,
                            verify=verify,
                            reason=(
                                f"{failure}: {exc} "
                                "(the MCP server and wired.json were already updated; "
                                "re-run `minni wire claude-code` once resolved)"
                            ),
                            extra=extras,
                        ))
                        continue

                    # Desktop records a *versioned* path, so a wire that moves
                    # the tree strands it on a version GC will later prune.
                    # Adopt is what first moves Desktop onto the wire tree;
                    # keeping it there is ordinary wiring's job, and a no-op
                    # until adoption has happened.
                    #
                    # Best-effort on purpose. Claude Desktop is a separate
                    # product wire does not own, and its config being corrupt,
                    # unreadable or mid-write must not fail a claude-code wire
                    # that otherwise succeeded — that would flip the whole run
                    # to `failed` and skip GC over a file we only touch as a
                    # courtesy. `wire-adopt`, where the operator asked for the
                    # Desktop move explicitly, stays strict.
                    try:
                        extras["claude_desktop"] = follow_claude_desktop(
                            install_root, dry_run=dry_run,
                        )
                    except (ClaudePluginError, OSError) as exc:
                        # OSError too: _move_desktop_arg wraps its own write
                        # now, but path probing (resolve/stat edges) can still
                        # raise one, and this block is the last line of defence.
                        # Letting it escape would abort the whole run with a
                        # traceback and no JSON at all — strictly worse than
                        # the `failed` result this block exists to avoid.
                        extras["claude_desktop"] = {
                            "changed": False, "reason": f"skipped: {exc}",
                        }
                        print(
                            f"[wire] claude-code: left Claude Desktop alone ({exc})",
                            file=sys.stderr,
                        )

                    # Wiring alone leaves a half-migrated machine: the stale
                    # marketplace is still there, so `/plugin update` will
                    # reinstall into the cache and rewrite installPath off the
                    # tree we just registered — the exact silent reversion this
                    # registration exists to stop.
                    if claude_adopt_pending():
                        extras["claude_adopt_pending"] = True
                        print(
                            "[wire] claude-code: the retired minni marketplace/cache "
                            "install is still present. Run `minni wire-adopt "
                            "claude-code` (then `--apply`) or `/plugin update` can "
                            "revert the plugin surface off the wire tree.",
                            file=sys.stderr,
                        )

                if spec.platform == "codex":
                    # Copying the manifest and smoke-running its entrypoint is
                    # not evidence that Codex enabled/trusted plugin hooks, or
                    # that already-running MCP sessions loaded this payload.
                    extras["lifecycle"] = {
                        "automatic_hooks": "not_verified",
                        "hook_probe_scope": "packaged_entrypoint_only",
                        "existing_host_sessions": "not_verified",
                    }
                    hook_gap_reason = (
                        "MCP wiring planned; automatic Codex hooks and existing "
                        "host sessions are not verified."
                        if dry_run else
                        "MCP configured; automatic Codex hooks and existing "
                        "host sessions were not verified."
                    )

                out.results.append(PlatformResult(
                    platform, "wired",
                    config_path=str(config_path) if config_path else None,
                    server_path=server_path,
                    agent=spec.agent,
                    workspace=str(workspace) if workspace else None,
                    verify=verify,
                    reason=hook_gap_reason,
                    extra=extras,
                ))

            any_wired = any(r.status == "wired" for r in out.results)
            if not dry_run and any_wired:
                gc_result = run_gc(
                    prune=prune_flag,
                    stdin_is_tty=stdin_is_tty,
                    dry_run=False,
                )
                out.gc = {
                    "pruned": gc_result.pruned,
                    "retained_in_use": gc_result.retained_in_use,
                    "skipped_no_tty": gc_result.skipped_no_tty,
                }
            elif dry_run:
                gc_result = run_gc(
                    prune=prune_flag,
                    stdin_is_tty=stdin_is_tty,
                    dry_run=True,
                )
                out.gc = {
                    "pruned": gc_result.would_prune,
                    "retained_in_use": gc_result.retained_in_use,
                    "skipped_no_tty": gc_result.skipped_no_tty,
                }

    except WireError as exc:
        print(str(exc), file=sys.stderr)
        # Always record a failed result. Pre-appended ALL_SKIPS rows alone would
        # make finalize_status recompute status="skipped" (D5) and hide a hard
        # payload/install failure from automation that keys on status=="failed".
        out.results.append(PlatformResult("?", "failed", reason=str(exc)))
        out.finalize_status(dry_run=dry_run)
        out.status = "failed"
        out.emit()
        return getattr(exc, "exit_code", 1)

    out.finalize_status(dry_run=dry_run)
    return out.emit()


def canonical_platform(platform: str) -> str:
    from minni.wire.platform import canonical_platform as _canon
    return _canon(platform)


def _exit2(message: str) -> int:
    print(message, file=sys.stderr)
    out = WireOutput(status="failed")
    out.results.append(PlatformResult("?", "failed", reason=message))
    import json
    print(json.dumps({
        "schema": 1,
        "status": "failed",
        "payload_version": None,
        "install_root": None,
        "results": [r.to_dict() for r in out.results],
        "gc": {},
    }, indent=2))
    return 2


def json_preflight(out: WireOutput) -> str:
    import json
    return json.dumps({
        "schema": out.schema,
        "status": out.status,
        "payload_version": out.payload_version,
        "install_root": out.install_root,
        "results": [r.to_dict() for r in out.results],
        "gc": out.gc,
    }, indent=2)
