#!/usr/bin/env python3
"""EffectivePrincipal — server-stamped single source of identity (G11 / SEC-002).

Caller-supplied ``agent_id`` (or ``agentId``) on the wire is NEVER authoritative.
This module is the sole resolution point used by the daemon:

* Resolve from explicit operator-controlled principal files under
  ``$MINNI_HOME/principals/<id>.json`` (0600) when present, OR
* Fall back to a trusted local default synthesized from the transport
  (UDS / stdio from the same host = operator context).

The stamped ``EffectivePrincipal`` is then used for ALL downstream decisions
(retrieval filters, vault derivation, audit attribution, writeback, etc.).
Mismatched caller-supplied agent_id is rejected with a structured JSON-RPC
error before any engine work occurs.

This is the keystone for all later governance (read policy, candidate pipeline,
deletion, cross-agent consent). No other module may mint or trust a raw
agent_id string from the caller.

Backwards compatibility: only via explicit server-side principal config files
that declare ``legacy_agent_ids``. There is no silent fallback in the hot path.

G11 minimal scope (per design doc + user query): Only the traditional agent_id-bearing
JSON-RPC methods (search, learn, read, feedback, log_event, resolve_contradiction)
plus the handoff from_agent claim receive the EffectivePrincipal stamp + mismatch
rejection. daemon.handoff/to_agent and internal per-agent helpers (_agent_vault etc.)
remain on validated claim strings for this increment; full threading of the
EffectivePrincipal object and G12+ read-policy / candidate pipeline are out of scope.
See CANONICAL_PRINCIPAL_NAMES for the authoritative file-name list.

Fields (per spec):
    agent_id: str                 — canonical stamped identity ("main", "codex", ...)
    workspace_id: str             — scoping domain (default "default")
    session_id: Optional[str]     — per-session nonce for correlation
    transport: str                — "uds" | "stdio" | "http" | ...
    capabilities: List[str]       — e.g. ["*"] or subset ["search","learn"]
    allowed_vault_roots: List[str]— absolute paths this principal may touch

Usage in handlers:
    from principal import resolve_effective_principal, IdentityMismatchError
    supplied = params.get("agent_id")
    try:
        p = resolve_effective_principal(supplied_agent_id=supplied, transport="uds")
    except IdentityMismatchError as e:
        return _make_error(-32000, str(e), request_id)
    agent_id = p.agent_id
    # ... pass p (or just agent_id) downstream
"""

from __future__ import annotations

import json
import logging
import os
import re as _re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, List, Optional

from minni.config import CANONICAL_SOVEREIGN_HOME

logger = logging.getLogger("minnid.principal")

PRINCIPALS_DIR: Path = Path(CANONICAL_SOVEREIGN_HOME) / "principals"

# Single source of truth for the canonical operator principal file names (G11 root-of-trust).
# "main" is included because it is the synthesized default and a reasonable operator choice
# for the primary local identity file. All probe, strict-detection, and legacy-alias logic
# must use this list so that an operator who only ships principals/main.json is handled
# uniformly (no synthesis override, aliases respected, etc.).
CANONICAL_PRINCIPAL_NAMES: tuple[str, ...] = ("local", "default", "operator", "main")
OPERATOR_RESERVED_AGENT_IDS: tuple[str, ...] = ("operator", "main")
# Fail-closed vault-roots sentinel for platform agents whose
# platform_agent_vault_roots entry is present but empty/malformed: a non-empty
# roots list that can never contain a real document (empty roots + caps would
# otherwise vacuous-allow every path via allows_vault_root). can_read_document
# must treat a roots list made ONLY of this sentinel as "no valid roots".
PLATFORM_NO_ROOTS_SENTINEL = "/.minni-platform-no-vault-roots"


def _has_any_principal_files(d: Path) -> bool:
    """Detect strict mode: whether any principal JSON file exists under the dir."""
    return any(p.is_file() and p.suffix == ".json" for p in d.glob("*.json"))


@dataclass(frozen=True)
class EffectivePrincipal:
    """Server-stamped identity. Immutable. Single source of truth for who is calling."""

    agent_id: str
    workspace_id: str = "default"
    session_id: Optional[str] = None
    transport: str = "uds"
    capabilities: List[str] = field(default_factory=lambda: ["*"])
    allowed_vault_roots: List[str] = field(default_factory=list)
    # #290: operator opt-in — this principal's OWN learn candidates resolve to
    # accepted at store time instead of waiting in the proposed queue.
    #
    # Deliberately NOT a capability. A capability grant would also unlock
    # resolve_candidate(accept), letting the agent self-approve ANY of its
    # candidates by hand; this grants only the narrow automatic path, and only
    # for the candidate the same call just staged. It defaults False everywhere
    # — synthesized principals, default-deny stamps, and platform agents — so
    # an operator opts in explicitly or not at all.
    auto_accept_own: bool = False
    # Why the resolver default-denied this stamp (None for capable principals):
    # "unknown_identity"   — supplied non-reserved id with no principals/<id>.json
    # "reserved_agent_id"  — wire claim of an operator-reserved id ("main"/"operator")
    # "agent_uninstalled"  — agent was explicitly uninstalled via `minni uninstall`
    # Diagnostic only: it lets the dispatch capability gate report WHY the deny
    # happened without re-deriving; it never grants anything (issue #121).
    deny_reason: Optional[str] = None

    def can(self, capability: str) -> bool:
        """Return True if the principal is allowed the named operation."""
        return "*" in self.capabilities or capability in self.capabilities

    def allows_vault_root(self, path: str | Path) -> bool:
        """Return True if path is under one of the allowed vault roots (or no restriction)."""
        if not self.allowed_vault_roots:
            if not self.capabilities:
                return False
            return True
        try:
            p = Path(path).resolve()
            for root in self.allowed_vault_roots:
                if p.is_relative_to(Path(root).resolve()):
                    return True
        except Exception:
            return False
        return False


class IdentityMismatchError(Exception):
    """Caller-supplied agent_id does not match the server-stamped EffectivePrincipal."""

    def __init__(self, supplied: str, stamped: str, detail: str = ""):
        msg = f"identity_mismatch: supplied '{supplied}' != stamped EffectivePrincipal '{stamped}'"
        if detail:
            msg += f" ({detail})"
        super().__init__(msg)
        self.supplied = supplied
        self.stamped = stamped


def _ensure_principals_dir(principals_dir: Optional[Path] = None) -> Path:
    """Ensure the principals/ directory exists with 0700 (like G04 SECURE_RUN_DIR).

    Called on every resolution path so the operator root-of-trust for identity is
    always present with safe permissions. Best-effort on non-POSIX.
    """
    d = principals_dir or PRINCIPALS_DIR
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(d, 0o700)
    except Exception:
        # Non-fatal on platforms without full POSIX chmod or when running as non-root
        # in a container; the subsequent file loads will still warn on bad file perms.
        pass
    return d


def _load_raw_principal_file(
    principal_name: str, principals_dir: Path, *, strict: bool = False
) -> Optional[dict]:
    """Best-effort load of a principal JSON file.

    When strict=True (we are about to trust this file for the authoritative stamp),
    a world-readable/writable file causes a hard error (security root-of-trust).
    Otherwise we warn + best-effort chmod the file to 0600 and continue (non-strict
    rollout safety). The directory is always ensured 0700 via _ensure_principals_dir.
    """
    _ensure_principals_dir(principals_dir)
    f = principals_dir / f"{principal_name}.json"
    if not f.is_file():
        return None
    try:
        try:
            mode = f.stat().st_mode
        except Exception as exc:
            if strict:
                raise RuntimeError(f"failed to stat principal file {f}: {exc}") from exc
            mode = 0o600
        if (mode & 0o077) != 0:
            if strict:
                raise RuntimeError(
                    f"principal file {f} must be 0600 (world-readable principal "
                    "config is a security risk for the identity root-of-trust)"
                )
            logger.warning(
                "principal file %s has overly permissive mode %o (expected 0600); "
                "best-effort chmod to 0600",
                f,
                mode,
            )
            try:
                os.chmod(f, 0o600)
            except Exception:
                pass
        data = json.loads(f.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except RuntimeError:
        if strict:
            raise
        logger.warning("failed to validate principal file %s", f)
    except Exception as exc:
        logger.warning("failed to parse principal file %s: %s", f, exc)
    return None


def _auto_accept_flag(raw_value: Any, *, where: str) -> bool:
    """Parse the #290 knob STRICTLY. Anything but JSON `true` is off.

    `bool()` on a JSON scalar fails OPEN on this knob, which is exactly
    backwards for the one field that disables the self-approval gate:
    bool("false"), bool("0"), bool("no") and bool("False") are all True. An
    operator writing `"auto_accept_own": "false"` — a natural JSON typo — would
    have silently ENABLED unattended durable writes.

    Only the boolean `True` enables it. A non-boolean is refused and logged, so
    a typo is visible rather than silently doing the opposite of what it says.
    """
    if raw_value is True:
        return True
    if raw_value is False or raw_value is None:
        return False
    logger.warning(
        "principal %s: auto_accept_own must be a JSON boolean, got %r (%s) — "
        "treating as DISABLED. Write true, not \"true\".",
        where, raw_value, type(raw_value).__name__,
    )
    return False


def _canonical_vault_dirname(agent_id: str) -> str:
    from minni.tools.author_principals import vault_dirname_for

    return vault_dirname_for(agent_id)


def _minni_home() -> Path:
    return Path(os.environ.get("MINNI_HOME") or (Path.home() / ".minni")).expanduser()


def _canonical_live_vault_root(agent_id: str) -> Path:
    """Product vault path: MINNI_HOME / AGENT_VAULT_DIRS slug, not an ACL basename."""
    return _minni_home() / _canonical_vault_dirname(agent_id)


def _acl_forbids_live_store(principal: EffectivePrincipal, live: Path) -> bool:
    """True when the stamp's vault-root ACL uniquely forbade the live store.

    ``PLATFORM_NO_ROOTS_SENTINEL`` / empty+no-caps is the fail-closed
    lockout. A read ACL that lists a backup still seeds the product live
    path (basename matching must not retarget the seed).
    """
    if principal.allows_vault_root(live):
        return False
    roots = principal.allowed_vault_roots
    if not roots:
        return True
    return all(r == PLATFORM_NO_ROOTS_SENTINEL for r in roots)


def _seed_own_vault(principal: EffectivePrincipal) -> None:
    """Seed this principal's canonical vault after identity is resolved.

    Must not run inside ``_principal_from_raw``: ``from_local_transport``
    loads the operator stamp on every RPC before the caller is known.
    Search-only and default-deny stamps must not write layout.

    ``allowed_vault_roots`` is a read ACL. Seed the live path
    ``MINNI_HOME / vault_dirname_for(agent_id)``, never the first ACL
    entry whose basename matches (a backup also named codex-vault, or a
    missing first hit that would skip a later live dir).
    Do not seed when the ACL uniquely forbade the store (sentinel /
    empty platform_agent_vault_roots). ``ensure_agent_vault`` already
    no-ops when that live path is missing.
    """
    if not (principal.can("learn") or principal.can("write")):
        return
    live = _canonical_live_vault_root(principal.agent_id)
    if _acl_forbids_live_store(principal, live):
        return
    from minni.vault_layout import ensure_agent_vault

    ensure_agent_vault(live)


def _principal_from_raw(
    raw: dict, *, transport: str, principals_dir: Path
) -> EffectivePrincipal:
    """Construct EffectivePrincipal from a raw JSON dict (with sane defaults)."""
    aid = validate_agent_id(str(raw.get("agent_id") or raw.get("id") or "main"))
    raw_roots = raw.get("allowed_vault_roots", []) or []
    norm_roots = []
    for x in raw_roots:
        p = str(x)
        try:
            expanded = Path(p).expanduser()
            rp = expanded.resolve()
            if not expanded.is_absolute():
                logger.warning(
                    "principal %s allowed_vault_root %r was relative; resolved against cwd to %s. "
                    "Operator configs should use absolute paths.",
                    aid, p, rp,
                )
            norm_roots.append(str(rp))
        except Exception:
            norm_roots.append(p)
    return EffectivePrincipal(
        agent_id=aid,
        workspace_id=str(raw.get("workspace_id", "default")),
        session_id=raw.get("session_id"),
        transport=transport,
        capabilities=list(raw.get("capabilities", ["*"])),
        allowed_vault_roots=norm_roots,
        auto_accept_own=_auto_accept_flag(
            raw.get("auto_accept_own", False), where=aid
        ),
    )


def from_operator_config(
    principal_name: str,
    *,
    principals_dir: Optional[Path] = None,
    transport: str = "uds",
    strict: bool = False,
) -> Optional[EffectivePrincipal]:
    """Load a specific principal by name from the operator config dir, or None."""
    d = principals_dir or PRINCIPALS_DIR
    _ensure_principals_dir(d)
    raw = _load_raw_principal_file(principal_name, d, strict=strict)
    if raw is None:
        return None
    if principal_name not in CANONICAL_PRINCIPAL_NAMES:
        aid = validate_agent_id(str(raw.get("agent_id") or raw.get("id") or principal_name))
        if raw.get("status") == "uninstalled" or is_agent_uninstalled(aid, principals_dir=d):
            return _default_deny_principal(
                aid, transport=transport, deny_reason="agent_uninstalled"
            )
    return _principal_from_raw(raw, transport=transport, principals_dir=d)


def from_local_transport(
    transport: str = "uds",
    *,
    principals_dir: Optional[Path] = None,
    strict: bool = False,
) -> EffectivePrincipal:
    """Return a trusted local principal.

    Preference order:
      1. explicit principals/<name>.json for any name in CANONICAL_PRINCIPAL_NAMES
         (local, default, operator, main — "main" last so explicit operator files win)
      2. synthesize a local default (agent_id="main"):
         - Fresh install (non-strict: NO principal files at all) → wide-open ``["*"]``
           operator, preserving the single-user zero-config UX.
         - Strict install (P3): principal files EXIST but none is a canonical
           operator/main file. The operator has clearly set up an identity model
           and did NOT author an operator principal, so a no-agent-id caller must
           NOT be silently elevated to a wide-open operator ``main`` — that let any
           local process on a shared multi-agent daemon claim full governance.
           Synthesize a default-deny ``main`` instead, unless the operator asserts
           the authenticated local-operator signal ``MINNI_LOCAL_OPERATOR`` (an
           operator-/env-controlled channel, never wire-controlled).
    """
    d = principals_dir or PRINCIPALS_DIR
    _ensure_principals_dir(d)
    for name in CANONICAL_PRINCIPAL_NAMES:
        p = from_operator_config(
            name, principals_dir=d, transport=transport, strict=strict
        )
        if p is not None:
            return p
    # No canonical operator config present.
    # RCM-003: resolve_effective_principal now rejects non-"main" supplied in this mode.
    if strict and not _local_operator_asserted():
        # P3: strict install without an authored operator/main file → default-deny.
        return EffectivePrincipal(
            agent_id="main",
            workspace_id="default",
            transport=transport,
            capabilities=[],
            allowed_vault_roots=[],
        )
    # Fresh install (or operator-asserted local operator) → trusted wide-open main.
    return EffectivePrincipal(
        agent_id="main",
        workspace_id="default",
        transport=transport,
        capabilities=["*"],
        allowed_vault_roots=[],
    )


def _local_operator_asserted() -> bool:
    """True when the operator has asserted the authenticated local-operator signal.

    ``MINNI_LOCAL_OPERATOR`` is set in the daemon's own environment (operator-
    controlled), never derived from wire input, so it is a trustworthy channel
    for re-enabling a wide-open synthesized ``main`` in a strict install that
    deliberately relies on the zero-config operator (single-user who added a
    per-agent file but wants the no-agent-id caller to remain operator)."""
    return os.environ.get("MINNI_LOCAL_OPERATOR", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


_AGENT_ID_RE = _re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')


def validate_agent_id(agent_id: str) -> str:
    """Validate an agent_id string against the canonical format.

    Accepts: lowercase alphanumeric, dots, underscores, hyphens. Must start
    with [a-z0-9]. Maximum 64 characters.

    Returns the agent_id unchanged if valid.
    Raises ValueError with a descriptive message if invalid.
    """
    if not isinstance(agent_id, str) or not agent_id:
        raise ValueError(f"agent_id must be a non-empty string, got {agent_id!r}")
    if not _AGENT_ID_RE.match(agent_id):
        raise ValueError(
            f"invalid agent_id {agent_id!r}: must match ^[a-z0-9][a-z0-9._-]{{0,63}}$ "
            f"(lowercase alphanumeric/dots/underscores/hyphens, max 64 chars)"
        )
    return agent_id


def _string_list(value: Any) -> list[str]:
    if isinstance(value, list):
        raw = value
    elif isinstance(value, str):
        raw = [value]
    else:
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def _principal_aliases(raw: dict) -> list[str]:
    # Support both spellings; legacy_agent_ids wins in resolve_effective_principal
    # for auth, but recall scope can safely include the union declared by the
    # same operator-owned file.
    aliases: list[str] = []
    aliases.extend(_string_list(raw.get("legacy_agent_ids")))
    aliases.extend(_string_list(raw.get("aliases")))
    return aliases


def _add_valid_agent(scope: list[str], seen: set[str], agent_id: str) -> None:
    try:
        agent_id = validate_agent_id(agent_id)
    except ValueError:
        logger.warning("Ignoring invalid principal alias in recall scope: %r", agent_id)
        return
    if agent_id not in seen:
        scope.append(agent_id)
        seen.add(agent_id)


_STATIC_AGENT_ID_ALIASES: dict[str, str] = {
    "claudecode": "claude-code",
    "antigravity": "gemini",
    "agy": "gemini",
}

_UNINSTALLED_FAMILY_SYNONYMS: dict[str, tuple[str, ...]] = {
    "claude-code": ("claudecode",),
    "claudecode": ("claude-code",),
    "gemini": ("antigravity", "agy"),
    "antigravity": ("gemini", "agy"),
    "agy": ("gemini", "antigravity"),
    "grok-build": ("grok",),
    "grok": ("grok-build",),
    "kilocode": ("kilo",),
    "kilo": ("kilocode",),
}

_REINSTALL_PLATFORM_HINTS: dict[str, str] = {
    "claude-code": "claude-code",
    "claudecode": "claude-code",
    "claude-desktop": "claude-desktop",
    "gemini": "gemini",
    "antigravity": "gemini",
    "agy": "gemini",
    "grok-build": "grok",
    "grok": "grok",
    "kilocode": "kilo",
    "kilo": "kilo",
    "codex": "codex",
    "cursor": "cursor",
    "devin": "devin",
    "muse": "muse",
}

_UNINSTALLED_MARKER_FILENAME = ".uninstalled"


def reinstall_platform_hint(agent_id: str) -> str:
    """Return the `minni wire <platform>` target for reinstalling `agent_id`."""
    norm = str(agent_id or "").strip().lower()
    return _REINSTALL_PLATFORM_HINTS.get(norm, norm or "<platform>")


def uninstalled_denial_message(agent_id: str) -> str:
    """Standard fail-loud error telling callers why an uninstalled agent failed and how to reinstall."""
    norm = str(agent_id or "").strip() or "unknown"
    return (
        f"agent '{norm}' is uninstalled; reinstall via "
        f"'minni wire {reinstall_platform_hint(norm)}'"
    )


def _principals_uninstalled_sig(d: Path) -> tuple[tuple[str, int, int], ...]:
    sig: list[tuple[str, int, int]] = []
    if not d.is_dir():
        return ()
    for name in CANONICAL_PRINCIPAL_NAMES:
        p = d / f"{name}.json"
        if p.is_file() and not p.is_symlink():
            try:
                st = p.stat()
                sig.append((p.name, int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                pass
    for p in sorted(d.glob("*.json")):
        if p.stem in CANONICAL_PRINCIPAL_NAMES or p.is_symlink() or not p.is_file():
            continue
        try:
            st = p.stat()
            sig.append((p.name, int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            pass
    marker = d / _UNINSTALLED_MARKER_FILENAME
    if marker.is_file() and not marker.is_symlink():
        try:
            st = marker.stat()
            sig.append((marker.name, int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            pass
    return tuple(sig)


def _expand_uninstalled_family(agent_id: str, found: set[str]) -> None:
    norm = str(agent_id or "").strip().lower()
    if not norm:
        return
    try:
        validate_agent_id(norm)
    except ValueError:
        return
    found.add(norm)
    for syn in _UNINSTALLED_FAMILY_SYNONYMS.get(norm, ()):
        found.add(syn)
    mapped = _STATIC_AGENT_ID_ALIASES.get(norm)
    if mapped:
        found.add(mapped)
        for syn in _UNINSTALLED_FAMILY_SYNONYMS.get(mapped, ()):
            found.add(syn)


@lru_cache(maxsize=64)
def _uninstalled_agent_ids_cached(
    principals_dir: str,
    sig: tuple[tuple[str, int, int], ...],
) -> frozenset[str]:
    del sig
    d = Path(principals_dir)
    found: set[str] = set()
    if not d.is_dir():
        return frozenset()
    for name in CANONICAL_PRINCIPAL_NAMES:
        raw = _load_raw_principal_file(name, d, strict=False)
        if not isinstance(raw, dict):
            continue
        raw_uninstalled = raw.get("uninstalled_agent_ids")
        if isinstance(raw_uninstalled, list):
            for item in raw_uninstalled:
                _expand_uninstalled_family(str(item), found)
    for stem, raw in _iter_principal_files(d, strict=False):
        if stem in CANONICAL_PRINCIPAL_NAMES or not isinstance(raw, dict):
            continue
        if raw.get("status") == "uninstalled":
            aid = str(raw.get("agent_id") or raw.get("id") or stem).strip()
            _expand_uninstalled_family(aid, found)
            _expand_uninstalled_family(stem, found)
            for alias in _principal_aliases(raw):
                _expand_uninstalled_family(alias, found)
    marker = d / _UNINSTALLED_MARKER_FILENAME
    if marker.is_file() and not marker.is_symlink():
        try:
            raw_marker = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(raw_marker, dict):
                items = raw_marker.get("uninstalled_agent_ids")
                if isinstance(items, list):
                    for item in items:
                        _expand_uninstalled_family(str(item), found)
        except Exception:
            pass
    return frozenset(found)


def uninstalled_agent_ids(principals_dir: Optional[Path] = None) -> set[str]:
    """Return all canonical agent IDs (and synonyms) explicitly marked uninstalled."""
    d = principals_dir or PRINCIPALS_DIR
    return set(_uninstalled_agent_ids_cached(str(d), _principals_uninstalled_sig(d)))


def is_agent_uninstalled(
    agent_id: str,
    *,
    principals_dir: Optional[Path] = None,
) -> bool:
    """Return True if `agent_id` (or its canonical target) is marked uninstalled."""
    norm = str(agent_id or "").strip().lower()
    if not norm:
        return False
    d = principals_dir or PRINCIPALS_DIR
    retired = _uninstalled_agent_ids_cached(str(d), _principals_uninstalled_sig(d))
    if norm in retired:
        return True
    try:
        canonical = _canonicalize_agent_id_cached(validate_agent_id(norm), str(d))
    except ValueError:
        return False
    return canonical in retired


def _iter_principal_files(d: Path, *, strict: bool):
    """Yield ``(stem, raw_dict)`` across canonical operator files then sorted per-agent files."""
    seen: set[str] = set()
    for name in CANONICAL_PRINCIPAL_NAMES:
        seen.add(name)
        p = d / f"{name}.json"
        if p.is_symlink() or not p.is_file():
            continue
        raw = _load_raw_principal_file(name, d, strict=strict)
        if raw:
            yield name, raw
    if not d.is_dir():
        return
    for p in sorted(d.glob("*.json")):
        stem = p.stem
        if stem in seen or p.is_symlink() or not p.is_file():
            continue
        try:
            validate_agent_id(stem)
        except ValueError:
            continue
        seen.add(stem)
        raw = _load_raw_principal_file(stem, d, strict=strict)
        if not raw:
            continue
        raw_id = str(raw.get("agent_id") or raw.get("id") or "").strip()
        if raw_id and raw_id != stem:
            continue
        yield stem, raw


@lru_cache(maxsize=256)
def _agent_scope_for_cached(agent_id: str, principals_dir: str) -> tuple[str, ...]:
    scope: list[str] = []
    seen: set[str] = set()
    _add_valid_agent(scope, seen, agent_id)

    d = Path(principals_dir)
    _ensure_principals_dir(d)
    for name, raw in _iter_principal_files(d, strict=False):
        default_id = "main" if name in CANONICAL_PRINCIPAL_NAMES else name
        canonical = str(raw.get("agent_id") or raw.get("id") or default_id).strip()
        aliases = _principal_aliases(raw)
        platform_ids = _string_list(raw.get("platform_agent_ids"))

        if agent_id == canonical or agent_id in platform_ids:
            for alias in aliases:
                _add_valid_agent(scope, seen, alias)
        elif (
            agent_id in aliases
            and name not in CANONICAL_PRINCIPAL_NAMES
            and canonical not in {"local", "default", "main", "operator"}
        ):
            _add_valid_agent(scope, seen, canonical)
            for alias in aliases:
                _add_valid_agent(scope, seen, alias)

    return tuple(scope)


def agent_scope_for(agent_id: str, principals_dir: Optional[Path] = None) -> list[str]:
    """Return the learning agent-id scope for a stamped caller.

    The scope is the caller id plus any legacy aliases declared in the same
    operator principal files that resolve_effective_principal reads. This is
    intentionally for learning rows only; document agents are a page taxonomy.
    """
    agent_id = validate_agent_id(str(agent_id))
    d = principals_dir or PRINCIPALS_DIR
    return list(_agent_scope_for_cached(agent_id, str(d)))


@lru_cache(maxsize=256)
def _canonicalize_agent_id_cached(supplied: str, principals_dir: str) -> str:
    d = Path(principals_dir)
    if d.is_dir():
        files = list(_iter_principal_files(d, strict=False))
        for _stem, raw in files:
            raw_id = str(raw.get("agent_id") or raw.get("id") or "").strip()
            if raw_id == supplied and supplied not in ("local", "default"):
                return supplied
        for stem, raw in files:
            if stem in CANONICAL_PRINCIPAL_NAMES:
                continue
            raw_agent = str(raw.get("agent_id") or raw.get("id") or stem).strip()
            if not raw_agent or raw_agent in {"local", "default", "main", "operator"}:
                continue
            try:
                validate_agent_id(raw_agent)
            except ValueError:
                continue
            if supplied in _principal_aliases(raw):
                return raw_agent
    return _STATIC_AGENT_ID_ALIASES.get(supplied, supplied)


def canonicalize_agent_id(agent_id: str, principals_dir: Optional[Path] = None) -> str:
    """Resolve legacy/platform host aliases to their canonical agent_id."""
    supplied = validate_agent_id(agent_id)
    d = principals_dir or PRINCIPALS_DIR
    return _canonicalize_agent_id_cached(supplied, str(d))


@lru_cache(maxsize=256)
def _handoff_aliases_for_cached(supplied: str, principals_dir: str) -> tuple[str, ...]:
    scope: list[str] = []
    seen: set[str] = set()
    _add_valid_agent(scope, seen, supplied)
    canonical = _canonicalize_agent_id_cached(supplied, principals_dir)
    _add_valid_agent(scope, seen, canonical)
    for alias_key, target_id in _STATIC_AGENT_ID_ALIASES.items():
        if target_id == canonical:
            _add_valid_agent(scope, seen, alias_key)
    d = Path(principals_dir)
    if d.is_dir():
        for stem, raw in _iter_principal_files(d, strict=False):
            if stem in CANONICAL_PRINCIPAL_NAMES:
                continue
            raw_agent = str(raw.get("agent_id") or raw.get("id") or stem).strip()
            if raw_agent == canonical:
                for alias in _principal_aliases(raw):
                    _add_valid_agent(scope, seen, alias)
    return tuple(scope)


def handoff_aliases_for(agent_id: str, principals_dir: Optional[Path] = None) -> list[str]:
    """Return strict 1:1 per-agent identity synonyms for handoff routing/inbox scope."""
    supplied = validate_agent_id(str(agent_id))
    d = principals_dir or PRINCIPALS_DIR
    return list(_handoff_aliases_for_cached(supplied, str(d)))


def clear_principal_caches() -> None:
    """Clear memoized principal scope and alias canonicalization caches."""
    _agent_scope_for_cached.cache_clear()
    _canonicalize_agent_id_cached.cache_clear()
    _handoff_aliases_for_cached.cache_clear()
    _uninstalled_agent_ids_cached.cache_clear()


agent_scope_for.cache_clear = clear_principal_caches  # type: ignore[attr-defined]
canonicalize_agent_id.cache_clear = clear_principal_caches  # type: ignore[attr-defined]
handoff_aliases_for.cache_clear = clear_principal_caches  # type: ignore[attr-defined]


def resolve_effective_principal(
    *,
    supplied_agent_id: Optional[str] = None,
    transport: str = "uds",
    principals_dir: Optional[Path] = None,
    operator_context: bool = False,
) -> EffectivePrincipal:
    """Resolve the single authoritative EffectivePrincipal for this request.

    Rules:
    - No supplied id means explicit local/operator context and resolves through
      the canonical operator principal order.
    - A supplied non-operator agent id first resolves principals/<agent_id>.json.
    - Unknown/fileless valid agent ids resolve to a default-deny principal.
    - Reserved operator ids ("main", "operator") require operator_context=True.
    - Per-agent file id mismatches still raise IdentityMismatchError.

    The returned principal (or the raised error) is the ONLY identity that
    downstream code is allowed to use. Vault layout is seeded only for this
    resolved principal's canonical vault, never as a side effect of loading
    the operator stamp.
    """
    principal = _stamp_effective_principal(
        supplied_agent_id=supplied_agent_id,
        transport=transport,
        principals_dir=principals_dir,
        operator_context=operator_context,
    )
    _seed_own_vault(principal)
    return principal


def _stamp_effective_principal(
    *,
    supplied_agent_id: Optional[str] = None,
    transport: str = "uds",
    principals_dir: Optional[Path] = None,
    operator_context: bool = False,
) -> EffectivePrincipal:
    """Stamp identity without mutating vault layout.

    Rules:
    - No supplied id means explicit local/operator context and resolves through
      the canonical operator principal order.
    - A supplied non-operator agent id first resolves principals/<agent_id>.json.
    - Unknown/fileless valid agent ids resolve to a default-deny principal.
    - Reserved operator ids ("main", "operator") require operator_context=True.
    - Per-agent file id mismatches still raise IdentityMismatchError.

    The returned principal (or the raised error) is the ONLY identity that
    downstream code is allowed to use.
    """
    d = principals_dir or PRINCIPALS_DIR
    _ensure_principals_dir(d)

    # Decide whether we are in "strict" mode (any principal file present)
    # Uses the single CANONICAL list so "main.json" (or any other) is detected uniformly.
    strict = _has_any_principal_files(d)

    if transport in ("uds", "stdio", "local", "test"):
        stamped = from_local_transport(transport, principals_dir=d, strict=strict)
    else:
        # Non-local transports would normally require authenticated principal id.
        # For G11 minimal we still give a local-style default (future work: mTLS etc.)
        stamped = from_local_transport("http", principals_dir=d, strict=strict)

    if supplied_agent_id is None:
        return stamped

    supplied_raw = str(supplied_agent_id).strip()
    if not supplied_raw:
        return stamped
    try:
        supplied = validate_agent_id(supplied_raw)
    except ValueError as exc:
        raise IdentityMismatchError(supplied_raw, stamped.agent_id, str(exc)) from exc

    if supplied in OPERATOR_RESERVED_AGENT_IDS and not operator_context:
        # RCM-003 anti-spoofing: a wire claim of a reserved operator id is never
        # honored on its own. MINNI_LOCAL_OPERATOR is the trusted escape hatch:
        # set in the daemon's own environment (operator-controlled, never
        # wire-controlled), it asserts operator context exactly like the
        # explicit operator_context flag (issue #121, Root B).
        if _local_operator_asserted():
            operator_context = True
        else:
            return _default_deny_principal(
                supplied, transport=transport, deny_reason="reserved_agent_id"
            )

    if operator_context:
        if supplied == stamped.agent_id:
            return stamped
        # The reserved operator ids are aliases of ONE local operator: an
        # operator-context claim of "operator" must normalize to the stamped
        # operator (synthesized/authored as e.g. "main"), not mismatch against
        # it (#132 review, P2). Only fires under trusted operator context —
        # wire callers without it were already denied above.
        if (
            supplied in OPERATOR_RESERVED_AGENT_IDS
            and stamped.agent_id in OPERATOR_RESERVED_AGENT_IDS
        ):
            return stamped
        if strict and supplied in OPERATOR_RESERVED_AGENT_IDS:
            aliases: list[str] = []
            for name in CANONICAL_PRINCIPAL_NAMES:
                raw = _load_raw_principal_file(name, d, strict=True)
                if raw:
                    aliases.extend(_principal_aliases(raw))
            if supplied in aliases:
                return stamped
        raise IdentityMismatchError(supplied, stamped.agent_id)

    if is_agent_uninstalled(supplied, principals_dir=d):
        return _default_deny_principal(
            supplied, transport=transport, deny_reason="agent_uninstalled"
        )
    canonical_supplied = canonicalize_agent_id(supplied, principals_dir=d)
    if canonical_supplied != supplied and is_agent_uninstalled(
        canonical_supplied, principals_dir=d
    ):
        return _default_deny_principal(
            canonical_supplied, transport=transport, deny_reason="agent_uninstalled"
        )

    agent_file_principal = from_operator_config(
        supplied, principals_dir=d, transport=transport, strict=True
    )
    if agent_file_principal is not None:
        if agent_file_principal.agent_id != supplied:
            raise IdentityMismatchError(supplied, agent_file_principal.agent_id)
        return agent_file_principal

    if not supplied:
        return stamped

    if supplied == stamped.agent_id:
        return stamped

    _PLATFORM_NO_ROOTS = [PLATFORM_NO_ROOTS_SENTINEL]

    def _default_platform_roots(agent_id: str) -> list[str]:
        roots = [str(_canonical_live_vault_root(agent_id).resolve())]
        if agent_id == "gemini":
            # The installer's vault_for("gemini") deliberately falls
            # back to the legacy ~/.gemini/minni-vault when it has data
            # and the canonical vault is missing (propagate.py). A
            # strict install upgraded without platform_agent_vault_roots
            # would otherwise stamp MCP with the legacy path while the
            # daemon principal rejects it via allows_vault_root.
            roots.append(
                str(Path("~/.gemini/minni-vault").expanduser().resolve())
            )
        return roots

    def _build_mapped_principal(
        raw: dict,
        *,
        cap_keys: tuple[str, ...],
        root_keys: tuple[str, ...],
        auto_keys: tuple[str, ...],
        label: str,
        strip_operator_caps: bool = False,
    ) -> EffectivePrincipal:
        resolved_caps: list[str] = []
        for k in cap_keys:
            cap_map = raw.get(k)
            if isinstance(cap_map, dict) and supplied in cap_map:
                raw_caps = cap_map[supplied]
                if isinstance(raw_caps, list):
                    resolved_caps = [str(c) for c in raw_caps]
                break
        if strip_operator_caps:
            resolved_caps = [
                c
                for c in resolved_caps
                if c not in ("*", "govern", "resolve_candidate")
            ]

        resolved_roots: Optional[list[str]] = None
        for k in root_keys:
            roots_map = raw.get(k)
            if isinstance(roots_map, dict) and supplied in roots_map:
                raw_roots = roots_map[supplied]
                if not isinstance(raw_roots, list) or not raw_roots:
                    resolved_roots = list(_PLATFORM_NO_ROOTS)
                else:
                    resolved_roots = [
                        str(Path(r).expanduser().resolve())
                        for r in raw_roots
                        if isinstance(r, str) and r.strip()
                    ]
                    if not resolved_roots:
                        resolved_roots = list(_PLATFORM_NO_ROOTS)
                break
        if resolved_roots is None:
            resolved_roots = _default_platform_roots(supplied)

        raw_auto: Any = False
        for k in auto_keys:
            auto_map = raw.get(k)
            if isinstance(auto_map, dict) and supplied in auto_map:
                raw_auto = auto_map[supplied]
                break
        resolved_auto = _auto_accept_flag(
            raw_auto,
            where=f"{label} {supplied}",
        )
        raw_ws = raw.get("workspace_id")
        resolved_ws = raw_ws if raw_ws is not None else stamped.workspace_id
        return EffectivePrincipal(
            agent_id=supplied,
            workspace_id=str(resolved_ws),
            session_id=raw.get("session_id"),
            transport=transport,
            capabilities=list(resolved_caps),
            allowed_vault_roots=resolved_roots,
            auto_accept_own=resolved_auto,
        )

    # Platform-hosted agents are not legacy aliases: they need their own stamped
    # principal so reads/writes are attributed to the actual surface (e.g. codex)
    # while the operator-controlled local principal file remains the trust root.
    if strict:
        for _name, raw in _iter_principal_files(d, strict=True):
            raw_ids = raw.get("platform_agent_ids")
            platform_ids = [str(a) for a in raw_ids] if isinstance(raw_ids, list) else []
            if supplied not in platform_ids:
                continue
            return _build_mapped_principal(
                raw,
                cap_keys=("platform_agent_capabilities",),
                root_keys=("platform_agent_vault_roots",),
                auto_keys=("platform_agent_auto_accept_own",),
                label="platform agent",
            )

    # Check legacy aliases declared across ALL principal files that exist (union).
    # No early break: an alias declared in secondary file (e.g. default.json) must be
    # honoured even if the primary (local.json) exists with an empty list.
    # H7 (NamedAgentNeverOperator): alias callers resolve to their OWN principal
    # with capabilities from an explicit map, never the operator stamp.
    if strict:
        for _name, raw in _iter_principal_files(d, strict=True):
            aliases = _principal_aliases(raw)
            if supplied not in aliases:
                continue
            return _build_mapped_principal(
                raw,
                cap_keys=("legacy_agent_capabilities", "platform_agent_capabilities"),
                root_keys=("legacy_agent_vault_roots", "platform_agent_vault_roots"),
                auto_keys=("legacy_agent_auto_accept_own", "platform_agent_auto_accept_own"),
                label="legacy alias",
                strip_operator_caps=True,
            )

    if strict and stamped.agent_id not in OPERATOR_RESERVED_AGENT_IDS:
        raise IdentityMismatchError(supplied, stamped.agent_id)

    return _default_deny_principal(
        supplied, transport=transport, deny_reason="unknown_identity"
    )


def _default_deny_principal(
    agent_id: str, *, transport: str, deny_reason: Optional[str] = None
) -> EffectivePrincipal:
    """Return a valid caller stamp with no capabilities and no vault roots."""
    return EffectivePrincipal(
        agent_id=validate_agent_id(agent_id),
        workspace_id="default",
        transport=transport,
        capabilities=[],
        allowed_vault_roots=[],
        deny_reason=deny_reason,
    )


# Convenience for handlers that want a ready-made JSON-RPC error payload
def make_mismatch_error(supplied: str, stamped: str, request_id: Any = None) -> dict:
    """Return a JSON-RPC error dict for identity mismatch (code -32000)."""
    # Local import to avoid any potential cycle with minnid
    try:
        from minni.minnid import _make_error  # type: ignore

        return _make_error(
            -32000,
            f"identity_mismatch: supplied agent_id '{supplied}' does not match server-stamped EffectivePrincipal '{stamped}'",
            request_id,
        )
    except Exception:
        # Fallback if imported standalone
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                "code": -32000,
                "message": f"identity_mismatch: supplied agent_id '{supplied}' does not match server-stamped EffectivePrincipal '{stamped}'",
            },
        }


def is_operator_principal(p: EffectivePrincipal) -> bool:
    """Return True if principal may perform governance actions (G14-G18).

    - resolve_candidate, force=true durable learn, etc.
    - The local "main" (synthesized on fresh installs or from principal file) is operator.
    - In strict mode, explicit capability "resolve_candidate"|"govern" or
      agent_id in the trusted operator set wins.
    - Never trusts caller-supplied strings; the p is already the stamped one.
    """
    caps = p.capabilities or []
    if "*" in caps or "resolve_candidate" in caps or "govern" in caps:
        return True
    # Only the explicit operator identities (not all canonical names) get governance by default.
    # "local"/"default" can be operator if they carry the cap or are the chosen main.
    if p.agent_id in ("main", "operator") and bool(caps):
        return True
    return False


def _candidate_minni_homes(principal: EffectivePrincipal) -> List[Path]:
    """Resolve candidate ``<minni_home>`` roots for shared ``vault/maps/`` validation."""
    homes: List[Path] = []
    env_home = (os.environ.get("MINNI_HOME") or "").strip()
    if env_home:
        homes.append(Path(env_home).expanduser())
    env_vault = (os.environ.get("MINNI_VAULT_PATH") or "").strip()
    if env_vault:
        vp = Path(env_vault).expanduser()
        if vp.name == "vault":
            homes.append(vp.parent)
    homes.append(PRINCIPALS_DIR.parent)
    homes.append(Path(CANONICAL_SOVEREIGN_HOME).expanduser())
    for root in principal.allowed_vault_roots or ():
        if not root or root == PLATFORM_NO_ROOTS_SENTINEL:
            continue
        rp = Path(root).expanduser()
        if rp.name == "vault" or rp.name.endswith("-vault"):
            homes.append(rp.parent)
    deduped: List[Path] = []
    seen: set[str] = set()
    for h in homes:
        key = str(h)
        if key not in seen:
            seen.add(key)
            deduped.append(h)
    return deduped


def is_trusted_repo_map_card_path(
    path_str: str,
    candidate_homes: List[Path],
) -> bool:
    """Return True iff *path_str* resolves strictly to ``<home>/vault/maps/<ws_slug>/<slug>.md``
    under one of *candidate_homes* with zero ``..`` segments and zero symlinks at
    ``vault``, ``maps``, ``<ws_slug>``, or ``<slug>.md``."""
    if not path_str or not isinstance(path_str, str):
        return False
    raw = Path(path_str).expanduser()
    if not raw.is_absolute() or ".." in raw.parts:
        return False
    try:
        if raw.is_symlink():
            return False
    except OSError:
        return False

    for home in candidate_homes:
        try:
            vault_raw = home / "vault"
            maps_raw = vault_raw / "maps"
            if vault_raw.is_symlink() or maps_raw.is_symlink():
                continue
            home_real = home.resolve()
            vault_real = home_real / "vault"
            maps_real = vault_real / "maps"
            if vault_real.is_symlink() or maps_real.is_symlink():
                continue

            rel: Optional[Path] = None
            if raw.is_relative_to(maps_raw):
                rel = raw.relative_to(maps_raw)
            elif raw.is_relative_to(maps_real):
                rel = raw.relative_to(maps_real)
            if (
                rel is None
                or len(rel.parts) != 2
                or ".." in rel.parts
                or rel.parts[0].startswith(".")
                or rel.parts[1].startswith(".")
                or not rel.parts[1].lower().endswith(".md")
            ):
                continue

            cur_raw = maps_raw
            cur_real = maps_real
            symlink_found = False
            for part in rel.parts:
                cur_raw = cur_raw / part
                cur_real = cur_real / part
                if cur_raw.is_symlink() or cur_real.is_symlink():
                    symlink_found = True
                    break
            if symlink_found:
                return False

            if not raw.resolve().is_relative_to(maps_real.resolve()):
                return False
            return True
        except OSError:
            continue
    return False


def _is_safe_shared_repo_map_path(
    path_str: str,
    principal: EffectivePrincipal,
) -> bool:
    """Return True iff *path_str* is strictly under ``<minni_home>/vault/maps/<ws>/<slug>.md``
    with zero ``..`` segments and zero symlinks at ``vault``, ``maps``, or below."""
    return is_trusted_repo_map_card_path(path_str, _candidate_minni_homes(principal))


def can_read_document(
    principal: Optional[EffectivePrincipal],
    workspace: str,
    doc_metadata: Optional[dict],
) -> bool:
    """G19: Single centralized read authorization gate (SEC-005).

    ALL read surfaces (minnid _handle_search/_handle_read/_handle_expand + handoff wikilinks,
    retrieval.retrieve/expand_result/search_*, agent_api.recall, any console/DB read path)
    MUST call this before surfacing doc/chunk content, provenance, or wikilink targets.

    - Respects EffectivePrincipal (never caller strings)
    - Reuses allows_vault_root (G12) + is_operator_principal (G14)
    - Workspace scoping (prep for G28; '*' = cross-ws shared)
    - Shared wiki/handoff/synthesis pages (agent=wiki:* or page_type) visible across agents when in roots
    - Private/local-only/foreign docs denied unless operator or same-agent
    - Blocked always denied
    - Minimal P2: no SQL ws predicate yet; path+privacy+agent+type based.
    """
    if principal is None or doc_metadata is None:
        return False
    if not isinstance(doc_metadata, dict):
        return False

    # Ownership is computed up front because the workspace and path gates
    # below both need it: legacy indexer rows (empty workspace_id, relative
    # path) are owner-readable but stay fail-closed for everyone else.
    _agent_early = str(
        doc_metadata.get("agent") or doc_metadata.get("sigil") or "unknown"
    ).strip()
    _page_type_early = str(doc_metadata.get("page_type") or "").lower()
    same_agent = _agent_early == principal.agent_id and not (
        _page_type_early == "session" and _agent_early.lower() == "unknown"
    )

    # Workspace scoping:
    # - Doc can use '*' or 'global' for cross-workspace shared knowledge.
    # - Call can use '*' for cross-workspace search/drill (used by multi-repo
    #   recall/expand when the principal stamp itself is unpinned 'default'/'*';
    #   Repo-First ranking + confidence floors govern tier order).
    # - Direct gate calls with workspace='default' still enforce strict equality
    #   against foreign stamped workspaces (preserving G19/short-circuit invariants).
    # - An EMPTY/missing doc workspace is a legacy unstamped row — treat it as
    #   owner-wildcard for same_agent, never '*' for foreign readers.
    doc_ws_raw = (
        doc_metadata.get("workspace_id")
        or doc_metadata.get("workspace")
        or doc_metadata.get("ws")
    )
    doc_ws = str(doc_ws_raw or "default").strip() or "default"
    call_ws = str(workspace or "default").strip() or "default"
    p_ws = str(getattr(principal, "workspace_id", "") or "default").strip() or "default"

    # Shared Living Repo Map cards (Wave 4): strictly under <minni_home>/vault/maps/
    # with symlink rejection, privacy=='safe', concrete doc workspace, and cross-agent
    # read permitted ONLY when neither call_ws nor principal.workspace_id is pinned
    # to a different concrete workspace.
    if _page_type_early == "repo_map":
        if _agent_early != "repo-map":
            return False
        if not doc_ws_raw or doc_ws in ("default", "*", "global"):
            return False
        if call_ws not in ("*", "default") and call_ws != doc_ws:
            return False
        if p_ws not in ("*", "default", "global") and p_ws != doc_ws:
            return False
        if not principal.capabilities or getattr(principal, "deny_reason", None):
            return False
        if principal.allowed_vault_roots and all(
            r == PLATFORM_NO_ROOTS_SENTINEL for r in principal.allowed_vault_roots
        ):
            return False
        repo_map_privacy = str(
            doc_metadata.get("privacy_level")
            or doc_metadata.get("privacy")
            or "safe"
        ).lower().strip()
        if repo_map_privacy != "safe":
            return False
        repo_map_path = (
            doc_metadata.get("path")
            or doc_metadata.get("source")
            or doc_metadata.get("filename")
        )
        if not repo_map_path or not _is_safe_shared_repo_map_path(str(repo_map_path), principal):
            return False
        return True

    if (
        doc_ws not in ("*", "global")
        and call_ws != "*"
        and doc_ws != call_ws
    ):
        if not (same_agent and (not doc_ws_raw or doc_ws == "default")):
            return False

    # Foreign sessions are denied independently of their filesystem location.
    # Apply this cheap gate before resolving every candidate path/root during
    # retrieval refill. Potential grants still pass the full symlink-aware
    # containment check below, including same-owner and operator sessions.
    agent_l = _agent_early.lower()
    if not same_agent and (
        _page_type_early == "session"
        or agent_l == "wiki:session"
        or agent_l.startswith("session:")
    ) and not is_operator_principal(principal):
        return False

    # Vault root containment (realpath, symlink-aware, via G12).
    # Absolute paths are root-checked as before (same-agent escape via an
    # absolute path outside the allowed roots stays denied). Relative paths
    # cannot be meaningfully resolved here (they would resolve against the
    # daemon cwd): a same-agent relative path is trusted as within the agent's
    # own vault (the path was stamped by the indexer, not the caller); a
    # foreign relative path is denied fail-closed.
    path = (
        doc_metadata.get("path")
        or doc_metadata.get("source")
        or doc_metadata.get("filename")
    )
    if path:
        try:
            if Path(path).expanduser().is_absolute():
                if not principal.allows_vault_root(path):
                    return False
            elif not principal.allowed_vault_roots:
                # Mirror allows_vault_root's unrestricted-principal semantics:
                # empty roots + capabilities = no path restriction; empty roots
                # + no capabilities = fail-closed.
                if not principal.capabilities:
                    return False
            elif not same_agent:
                return False
            elif all(
                r == PLATFORM_NO_ROOTS_SENTINEL
                for r in principal.allowed_vault_roots
            ):
                # Review r2 (P2): a roots list holding ONLY the fail-closed
                # sentinel means the operator explicitly zeroed this platform
                # agent's vault roots — the same-agent shortcut for legacy
                # relative-path rows must not bypass that; deny like the
                # no-valid-roots state it represents.
                return False
        except Exception:
            return False

    privacy = str(
        doc_metadata.get("privacy_level")
        or doc_metadata.get("privacy")
        or "safe"
    ).lower().strip()
    if privacy == "blocked":
        return False

    agent = str(
        doc_metadata.get("agent") or doc_metadata.get("sigil") or "unknown"
    ).strip()
    agent_l = agent.lower()
    page_type = str(doc_metadata.get("page_type") or "").lower()

    # Same-agent → visible (if vault/privacy passed). Exception: the legacy
    # "unknown" sentinel must not count as a real owner for session pages — a
    # principal literally named "unknown" must not inherit every unattributed
    # session via the same-agent shortcut.
    if agent == principal.agent_id and not (
        page_type == "session" and agent_l == "unknown"
    ):
        return True

    # Legacy "unknown"-attributed docs are visible to any *capable* principal,
    # but never to a default-deny stamp (no capabilities AND no vault roots = an
    # unknown/unauthorized identity). allows_vault_root already gates pathed docs
    # for default-deny; this also closes pathless agent="unknown" docs. (B2.)
    # Session pages already handled above — unknown+session never reaches here
    # for non-operators.
    if agent == "unknown" and (principal.capabilities or principal.allowed_vault_roots):
        return True

    # Operator/governance principals may read non-blocked foreign content within their roots
    # (for audit, resolve, oversight). Still vault-gated.
    if is_operator_principal(principal):
        return True

    # Foreign agent + private or local-only → explicit deny (G20 core)
    if privacy in {"private", "local-only"}:
        return False

    # Shared wiki / handoff / synthesis / decision pages are intentionally cross-visible
    # when the principal's vault roots allow the path and the page is not private.
    # (session deliberately excluded — see above.)
    if (
        page_type in {"wiki", "handoff", "synthesis", "decision"}
        or agent_l.startswith(("wiki:", "handoff"))
    ):
        # Seam 6 (reality-bench): no bare substring match — an author id that
        # merely CONTAINS "wiki"/"handoff" (e.g. "kiwiki", "nohandoff-bot") is
        # an ordinary agent and stays default-deny cross-agent.
        return True

    # Default-deny any other cross-agent case
    return False


def allows_cross_agent_recall(principal: EffectivePrincipal) -> bool:
    """Return True if principal may opt into cross-agent learning recall (search.cross_agent)."""
    caps = principal.capabilities or []
    if "*" in caps or "cross_agent" in caps or "govern" in caps:
        return True
    return is_operator_principal(principal)


def make_capability_denied_error(
    capability: str,
    method: str,
    request_id: Any = None,
    *,
    principal_id: Optional[str] = None,
    deny_reason: Optional[str] = None,
) -> dict:
    """Return JSON-RPC -32004 for a missing stamped-principal capability."""
    if deny_reason == "agent_uninstalled" and principal_id:
        msg = (
            f"capability_denied: {uninstalled_denial_message(principal_id)} "
            f"(capability={capability!r}, method={method!r})"
        )
    else:
        msg = f"capability_denied: {capability!r} required for {method!r}"
        if principal_id:
            msg += f" (principal={principal_id!r})"
    try:
        from minni.minnid import _make_error  # type: ignore

        return _make_error(-32004, msg, request_id)
    except Exception:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32004, "message": msg},
        }


def _write_principal_json_0600(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except Exception:
        pass
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _resolve_target_principals_dir(
    principals_dir: Optional[Path] = None,
    minni_home: Optional[Path] = None,
) -> Path:
    if principals_dir is not None:
        return Path(principals_dir).expanduser()
    if minni_home is not None:
        return Path(minni_home).expanduser() / "principals"
    if os.environ.get("MINNI_HOME"):
        return _minni_home() / "principals"
    return PRINCIPALS_DIR


def _uninstall_family_set(agent_id: str) -> set[str]:
    found: set[str] = set()
    _expand_uninstalled_family(agent_id, found)
    return found


def retire_agent_principal(
    agent_id: str,
    *,
    principals_dir: Optional[Path] = None,
    minni_home: Optional[Path] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Lock out `agent_id` in principals config without touching historical shared DB data."""
    norm = validate_agent_id(str(agent_id).strip().lower())
    if norm in OPERATOR_RESERVED_AGENT_IDS or norm in ("local", "default"):
        raise ValueError(f"cannot uninstall reserved operator principal {norm!r}")
    d = _resolve_target_principals_dir(principals_dir=principals_dir, minni_home=minni_home)
    canonical = canonicalize_agent_id(norm, principals_dir=d)
    if canonical in OPERATOR_RESERVED_AGENT_IDS or canonical in ("local", "default"):
        raise ValueError(f"cannot uninstall reserved operator principal {canonical!r}")

    family = _uninstall_family_set(canonical) | _uninstall_family_set(norm)
    updated_files: list[str] = []

    wrote_operator_file = False
    for name in CANONICAL_PRINCIPAL_NAMES:
        path = d / f"{name}.json"
        if not path.is_file() or path.is_symlink():
            continue
        raw = _load_raw_principal_file(name, d, strict=False)
        if not isinstance(raw, dict):
            continue
        doc = dict(raw)
        existing_uninstalled = [
            str(x).strip().lower()
            for x in (doc.get("uninstalled_agent_ids") or [])
            if str(x).strip()
        ]
        if canonical not in existing_uninstalled:
            existing_uninstalled.append(canonical)
        doc["uninstalled_agent_ids"] = sorted(dict.fromkeys(existing_uninstalled))
        if isinstance(doc.get("platform_agent_ids"), list):
            kept_platform = [
                x for x in doc["platform_agent_ids"] if str(x).strip().lower() not in family
            ]
            removed_platform = [
                str(x).strip()
                for x in doc["platform_agent_ids"]
                if str(x).strip().lower() in family
            ]
            doc["platform_agent_ids"] = kept_platform
            if removed_platform:
                prior_map = dict(doc.get("_uninstalled_platform_agent_ids") or {})
                prior_map[canonical] = removed_platform
                doc["_uninstalled_platform_agent_ids"] = prior_map
        if isinstance(doc.get("legacy_agent_ids"), list):
            doc["legacy_agent_ids"] = [
                x for x in doc["legacy_agent_ids"] if str(x).strip().lower() not in family
            ]
        if isinstance(doc.get("aliases"), list):
            doc["aliases"] = [
                x for x in doc["aliases"] if str(x).strip().lower() not in family
            ]
        wrote_operator_file = True
        updated_files.append(str(path))
        if not dry_run:
            _write_principal_json_0600(path, doc)

    for stem in sorted(dict.fromkeys([canonical, norm])):
        agent_path = d / f"{stem}.json"
        if agent_path.is_file() and not agent_path.is_symlink():
            raw_agent = _load_raw_principal_file(stem, d, strict=False)
            if isinstance(raw_agent, dict):
                doc = dict(raw_agent)
                if doc.get("status") != "uninstalled" and not isinstance(
                    doc.get("_uninstalled_restore"), dict
                ):
                    stash: dict[str, Any] = {}
                    for key in ("capabilities", "allowed_vault_roots", "auto_accept_own"):
                        if key in doc:
                            stash[key] = doc[key]
                    doc["_uninstalled_restore"] = stash
                doc["status"] = "uninstalled"
                doc["capabilities"] = []
                doc["allowed_vault_roots"] = [PLATFORM_NO_ROOTS_SENTINEL]
                doc["auto_accept_own"] = False
                updated_files.append(str(agent_path))
                if not dry_run:
                    _write_principal_json_0600(agent_path, doc)

    if not wrote_operator_file:
        # Non-strict / single-file layout without canonical operator JSON: record in non-.json state
        # file so _has_any_principal_files() strict-mode detection stays unchanged.
        marker = d / _UNINSTALLED_MARKER_FILENAME
        existing_marker: dict[str, Any] = {"uninstalled_agent_ids": []}
        if marker.is_file() and not marker.is_symlink():
            try:
                loaded = json.loads(marker.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing_marker = loaded
            except Exception:
                pass
        items = [
            str(x).strip().lower()
            for x in (existing_marker.get("uninstalled_agent_ids") or [])
            if str(x).strip()
        ]
        if canonical not in items:
            items.append(canonical)
        existing_marker["uninstalled_agent_ids"] = sorted(dict.fromkeys(items))
        updated_files.append(str(marker))
        if not dry_run:
            _write_principal_json_0600(marker, existing_marker)

    if not dry_run:
        clear_principal_caches()

    return {
        "agent_id": canonical,
        "updated_files": updated_files,
        "dry_run": dry_run,
    }


def reinstate_agent_principal(
    agent_id: str,
    *,
    principals_dir: Optional[Path] = None,
    minni_home: Optional[Path] = None,
    author_missing: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Clear `agent_id` lockout from principals config and restore its per-agent template if needed."""
    norm = validate_agent_id(str(agent_id).strip().lower())
    d = _resolve_target_principals_dir(principals_dir=principals_dir, minni_home=minni_home)
    canonical = canonicalize_agent_id(norm, principals_dir=d)
    family = _uninstall_family_set(canonical) | _uninstall_family_set(norm)
    updated_files: list[str] = []

    for name in CANONICAL_PRINCIPAL_NAMES:
        path = d / f"{name}.json"
        if not path.is_file() or path.is_symlink():
            continue
        raw = _load_raw_principal_file(name, d, strict=False)
        if not isinstance(raw, dict):
            continue
        doc = dict(raw)
        changed = False
        raw_uninstalled = doc.get("uninstalled_agent_ids")
        if isinstance(raw_uninstalled, list):
            kept = [x for x in raw_uninstalled if str(x).strip().lower() not in family]
            if len(kept) != len(raw_uninstalled):
                doc["uninstalled_agent_ids"] = kept
                changed = True
        saved_map = doc.get("_uninstalled_platform_agent_ids")
        restored_ids: list[str] = []
        if isinstance(saved_map, dict):
            saved_map = dict(saved_map)
            for key in list(saved_map.keys()):
                if str(key).strip().lower() in family:
                    vals = saved_map.pop(key)
                    if isinstance(vals, list):
                        restored_ids.extend(str(v) for v in vals if str(v).strip())
                    changed = True
            if saved_map:
                doc["_uninstalled_platform_agent_ids"] = saved_map
            else:
                doc.pop("_uninstalled_platform_agent_ids", None)
        if isinstance(doc.get("platform_agent_ids"), list):
            cur = [str(x) for x in doc["platform_agent_ids"]]
            to_add = restored_ids if restored_ids else [canonical]
            for item in to_add:
                if item not in cur:
                    cur.append(item)
                    changed = True
            doc["platform_agent_ids"] = cur
        if changed:
            updated_files.append(str(path))
            if not dry_run:
                _write_principal_json_0600(path, doc)

    marker = d / _UNINSTALLED_MARKER_FILENAME
    if marker.is_file() and not marker.is_symlink():
        try:
            raw_marker = json.loads(marker.read_text(encoding="utf-8"))
        except Exception:
            raw_marker = None
        if isinstance(raw_marker, dict) and isinstance(raw_marker.get("uninstalled_agent_ids"), list):
            kept = [
                x for x in raw_marker["uninstalled_agent_ids"]
                if str(x).strip().lower() not in family
            ]
            if len(kept) != len(raw_marker["uninstalled_agent_ids"]):
                updated_files.append(str(marker))
                if not dry_run:
                    if kept:
                        _write_principal_json_0600(
                            marker, {"uninstalled_agent_ids": kept}
                        )
                    else:
                        marker.unlink(missing_ok=True)

    resolved_home = Path(minni_home).expanduser() if minni_home is not None else d.parent
    needs_template = False
    for stem in sorted(dict.fromkeys([canonical, norm])):
        agent_path = d / f"{stem}.json"
        if agent_path.is_file() and not agent_path.is_symlink():
            raw_agent = _load_raw_principal_file(stem, d, strict=False)
            if isinstance(raw_agent, dict) and raw_agent.get("status") == "uninstalled":
                stash = raw_agent.get("_uninstalled_restore")
                if isinstance(stash, dict):
                    doc = dict(raw_agent)
                    doc.pop("status", None)
                    doc.pop("_uninstalled_restore", None)
                    for key in ("capabilities", "allowed_vault_roots", "auto_accept_own"):
                        if key in stash:
                            doc[key] = stash[key]
                    updated_files.append(str(agent_path))
                    if not dry_run:
                        _write_principal_json_0600(agent_path, doc)
                else:
                    from minni.tools.author_principals import AGENT_VAULT_DIRS

                    if stem in AGENT_VAULT_DIRS:
                        needs_template = True
                    else:
                        doc = dict(raw_agent)
                        doc.pop("status", None)
                        doc["capabilities"] = ["read", "write"]
                        doc["allowed_vault_roots"] = [str(resolved_home / f"{stem}-vault")]
                        updated_files.append(str(agent_path))
                        if not dry_run:
                            _write_principal_json_0600(agent_path, doc)

    agent_path = d / f"{canonical}.json"
    if not needs_template and not agent_path.is_file() and author_missing and _has_any_principal_files(d):
        # If strict mode has per-agent principal files (e.g. codex.json) and not only local.json,
        # ensure canonical gets templated back if it's in AGENT_VAULT_DIRS.
        has_local_only = any((d / f"{n}.json").is_file() for n in CANONICAL_PRINCIPAL_NAMES)
        has_per_agent = any(
            p.is_file() and p.stem not in CANONICAL_PRINCIPAL_NAMES
            for p in d.glob("*.json")
        )
        if has_per_agent or not has_local_only:
            needs_template = True

    if needs_template:
        from minni.tools.author_principals import AGENT_VAULT_DIRS, author_principals

        if canonical in AGENT_VAULT_DIRS:
            authored = author_principals(
                minni_home=resolved_home,
                principals_dir=d,
                agent_ids=[canonical],
                include_uninstalled=True,
                apply=not dry_run,
            )
            if authored:
                updated_files.append(authored[0]["path"])

    if not dry_run:
        clear_principal_caches()

    return {
        "agent_id": canonical,
        "updated_files": updated_files,
        "changed": bool(updated_files),
        "dry_run": dry_run,
    }


def strip_vault_root_from_principals(
    vault_paths: list[Path],
    *,
    principals_dir: Optional[Path] = None,
    minni_home: Optional[Path] = None,
    dry_run: bool = False,
) -> list[str]:
    """Remove purged personal `vault_paths` from sibling principals' `allowed_vault_roots`."""
    d = _resolve_target_principals_dir(principals_dir=principals_dir, minni_home=minni_home)
    if not d.is_dir() or not vault_paths:
        return []
    targets = {str(Path(p).expanduser().resolve()) for p in vault_paths}
    target_names = {Path(p).name for p in vault_paths}
    touched: list[str] = []

    def _keep_root(raw_root: Any) -> bool:
        s = str(raw_root or "").strip()
        if not s:
            return False
        try:
            rp = Path(s).expanduser().resolve()
            if str(rp) in targets:
                return False
            if rp.name in target_names and any(rp == t or rp.is_relative_to(t) for t in (Path(x) for x in targets)):
                return False
        except Exception:
            pass
        return True

    for p in sorted(d.glob("*.json")):
        if p.is_symlink() or not p.is_file():
            continue
        raw = _load_raw_principal_file(p.stem, d, strict=False)
        if not isinstance(raw, dict):
            continue
        doc = dict(raw)
        changed = False
        if isinstance(doc.get("allowed_vault_roots"), list):
            kept = [r for r in doc["allowed_vault_roots"] if _keep_root(r)]
            if len(kept) != len(doc["allowed_vault_roots"]):
                doc["allowed_vault_roots"] = kept
                changed = True
        if isinstance(doc.get("platform_agent_vault_roots"), dict):
            new_map = {}
            for k, v in doc["platform_agent_vault_roots"].items():
                if isinstance(v, list):
                    kept = [r for r in v if _keep_root(r)]
                    if len(kept) != len(v):
                        changed = True
                    new_map[k] = kept
                else:
                    new_map[k] = v
            doc["platform_agent_vault_roots"] = new_map
        if changed:
            touched.append(str(p))
            if not dry_run:
                _write_principal_json_0600(p, doc)
    if touched and not dry_run:
        clear_principal_caches()
    return touched
