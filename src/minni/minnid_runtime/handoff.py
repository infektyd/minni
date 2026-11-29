import asyncio
import hashlib
import json
import logging
import os
import re
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from minni.config import CANONICAL_SOVEREIGN_HOME

from .redaction import redact_value


logger = logging.getLogger("minnid")

HANDOFF_KINDS = frozenset({"handoff", "candidate_learning", "request", "answer"})
HANDOFF_ACK_STATUSES = {"accepted", "rejected_stale", "rejected_contradicts", "rejected_scope"}
_STATIC_REVERSE_ALIASES: dict[str, tuple[str, ...]] = {
    "claude-code": ("claudecode",),
    "gemini": ("antigravity", "agy"),
}


def _canon_agent_or_raw(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        from minni.principal import canonicalize_agent_id

        return canonicalize_agent_id(raw)
    except Exception:
        return raw


def _recipient_scope_for(agent_id: str) -> set[str]:
    from minni.principal import canonicalize_agent_id, handoff_aliases_for

    clean = str(agent_id or "").strip()
    if not clean:
        return set()
    scope: set[str] = {clean}
    try:
        canonical = canonicalize_agent_id(clean)
        scope.add(canonical)
    except Exception:
        canonical = clean
    try:
        scope.update(handoff_aliases_for(clean))
    except Exception:
        pass
    scope.update(_STATIC_REVERSE_ALIASES.get(canonical, ()))
    return scope


def _agent_matches_scope(
    target: Any, caller_agent: str, scope: Optional[set[str]] = None
) -> bool:
    target_str = str(target or "").strip()
    if not target_str:
        return False
    allowed = scope if scope is not None else _recipient_scope_for(caller_agent)
    if target_str in allowed:
        return True
    return _canon_agent_or_raw(target_str) == _canon_agent_or_raw(caller_agent)


class HandoffStoreError(RuntimeError):
    """SQLite handoff-lease read failed.

    Must not be collapsed into an empty result: callers polling for handoffs
    would otherwise wait out a timeout as if nothing were pending (PLUMB-T7 / #231).
    """


def agent_env_key(agent_id: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", agent_id.upper()).strip("_")


def default_agent_vault(agent_id: str) -> Path:
    aliases = {
        "claude-code": "claudecode",
        "claudecode": "claudecode",
        "codex": "codex",
        # Preserve hyphenated canonical slugs; the Grok overlay polls these vault names.
        # Any hyphenated id whose vault dir keeps the hyphen MUST be listed here --
        # the fallback below strips non-alphanumerics, so an unlisted `foo-bar`
        # resolves to `foobar-vault` and silently misses its real vault. See
        # test_default_agent_vault_matches_agent_vault_dirs.
        "claude-science": "claude-science",
        "grok-build": "grok-build",
        "grok-beta": "grok-beta",
        "grok": "grok",
    }
    slug = aliases.get(agent_id, re.sub(r"[^a-z0-9]+", "", agent_id.lower()) or "agent")
    home_raw = os.environ.get("MINNI_HOME") or CANONICAL_SOVEREIGN_HOME
    return Path(os.path.expanduser(str(home_raw))) / f"{slug}-vault"


def agent_vault(agent_id: str) -> tuple[Path, bool]:
    mapping_raw = os.environ.get("MINNI_AGENT_VAULTS", "")
    if mapping_raw:
        try:
            mapping = json.loads(mapping_raw)
            if isinstance(mapping, dict) and agent_id in mapping:
                return Path(os.path.expanduser(str(mapping[agent_id]))), True
        except json.JSONDecodeError:
            logger.warning("Invalid MINNI_AGENT_VAULTS JSON; using defaults")

    env_key = f"MINNI_{agent_env_key(agent_id)}_VAULT_PATH"
    if os.environ.get(env_key):
        return Path(os.path.expanduser(os.environ[env_key])), True
    return default_agent_vault(agent_id), False


def ensure_handoff_vault(vault_path: Path) -> None:
    from minni.vault_layout import (
        _INDEX_HEADER,
        _LOG_HEADER,
        _reject_symlink_or_escape,
        _resolved_vault_root,
        _seed_exclusive_file,
    )

    root_real = _resolved_vault_root(vault_path)
    for rel in (
        "raw",
        "wiki",
        "wiki/handoffs",
        "schema",
        "logs",
        "inbox",
        "outbox",
    ):
        dest = vault_path / rel
        _reject_symlink_or_escape(dest, root_real, rel)
        dest.mkdir(parents=True, exist_ok=True)
    for rel, header in (("log.md", _LOG_HEADER), ("index.md", _INDEX_HEADER)):
        dest = vault_path / rel
        _reject_symlink_or_escape(dest, root_real, rel)
        if dest.exists():
            continue
        _seed_exclusive_file(dest, header)


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:80] or "handoff"


def _handoff_wiki_filename(packet: dict, stamp: str) -> str:
    """Date+slug+lease slug still collides when slugify lowercases the PK."""
    title = re.sub(r"[\r\n\t]+", " ", str(packet.get("task") or "")).strip()
    slug = slugify(f"{packet['from_agent']}-to-{packet['to_agent']}-{title}")
    raw = str(packet.get("lease_id") or packet.get("trace_id") or stamp)
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return f"{stamp[:8]}-{slug}-{slugify(raw)}-{digest}.md"


def _handoff_packet_filename(packet: dict, stamp: str) -> str:
    """stamp+task-slug+trace[:8] collides; include lease_id (or full trace)."""
    slug = slugify(str(packet.get("task") or "handoff"))
    raw = str(packet.get("lease_id") or packet.get("trace_id") or stamp)
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return f"{stamp}-{slug}-{slugify(raw)}-{digest}.json"


def write_json(path: Path, data: dict) -> None:
    from minni.afm_writer import _atomic_write_text

    _atomic_write_text(
        path, json.dumps(data, indent=2, sort_keys=True) + "\n"
    )


def parse_iso_ts(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        from datetime import datetime, timezone
        text = value.replace("Z", "+00:00")
        return datetime.fromisoformat(text).astimezone(timezone.utc).timestamp()
    except Exception:
        return None


def iso_from_epoch(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def known_agent_vaults() -> list[Path]:
    from minni.principal import canonicalize_agent_id, is_agent_uninstalled
    from minni.tools.author_principals import AGENT_VAULT_DIRS

    vault_to_agent = {v: k for k, v in AGENT_VAULT_DIRS.items()}

    def _is_uninstalled_vault(vault_path: Path) -> bool:
        name = vault_path.name
        if not name.endswith("-vault") or name == "vault":
            return False
        candidate = vault_to_agent.get(name) or canonicalize_agent_id(name[:-6])
        return is_agent_uninstalled(candidate)

    vaults = []
    mapping_raw = os.environ.get("MINNI_AGENT_VAULTS", "")
    if mapping_raw:
        try:
            mapping = json.loads(mapping_raw)
            if isinstance(mapping, dict):
                vaults.extend(Path(os.path.expanduser(str(v))) for v in mapping.values())
        except json.JSONDecodeError:
            pass
    # Resolve at call time (matches config.py providers/secrets pattern) so
    # MINNI_HOME overrides are honored without hardcoding ~/.minni.
    root = Path(os.environ.get("MINNI_HOME", os.path.expanduser("~/.minni")))
    if root.exists():
        vaults.extend(root.glob("*-vault"))
    return [p for p in dict.fromkeys(vaults) if not _is_uninstalled_vault(p)]


# SEC-014: caps for audit-log fields. Mirrors the TS helper in
# plugins/minni/src/vault.ts so a forged summary written by one
# daemon cannot be parsed as multiple `## [...]` entries by either reader.
AUDIT_SUMMARY_MAX = 500
AUDIT_DETAIL_LINE_MAX = 1000
AUDIT_DETAIL_BLOCK_MAX = 4000


def escape_audit_field(value: str, *, mode: str = "inline", max_len: Optional[int] = None) -> str:
    """Escape an audit-log field so injected newlines or leading `#` cannot
    forge a new `## [...]` log entry.

    - mode="inline" (tool, summary): collapse \\ \\r \\n to literal escapes so
      the header line stays single-line. Prefix a leading `#` with `\\`.
    - mode="block" (details): keep real newlines but escape any per-line
      leading `#` so the parser can't mistake them for entry headers.
    """
    v = "" if value is None else str(value)
    if mode == "inline":
        v = v.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")
        if v.startswith("#"):
            v = "\\" + v
    else:
        v = "\n".join(("\\" + ln) if ln.startswith("#") else ln for ln in v.split("\n"))
    if max_len is not None and len(v) > max_len:
        v = v[: max(0, max_len - 1)] + "…"
    return v


def escape_audit_details_block(raw: str) -> str:
    out_lines = []
    for ln in raw.split("\n"):
        escaped = ("\\" + ln) if ln.startswith("#") else ln
        if len(escaped) > AUDIT_DETAIL_LINE_MAX:
            escaped = escaped[: max(0, AUDIT_DETAIL_LINE_MAX - 1)] + "…"
        out_lines.append(escaped)
    block = "\n".join(out_lines)
    if len(block) > AUDIT_DETAIL_BLOCK_MAX:
        block = block[: max(0, AUDIT_DETAIL_BLOCK_MAX - 1)] + "…"
    return block


def append_handoff_audit(vault_path: Path, tool: str, summary: str, details: dict) -> None:
    from minni.vault_layout import (
        _LOG_HEADER,
        _append_regular_file,
        _reject_symlink_or_escape,
        _resolved_vault_root,
        _seed_exclusive_file,
    )

    ensure_handoff_vault(vault_path)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    safe_tool = escape_audit_field(tool, mode="inline", max_len=200)
    safe_summary = escape_audit_field(summary, mode="inline", max_len=AUDIT_SUMMARY_MAX)
    raw_details = json.dumps(details, indent=2, sort_keys=True)
    safe_details = escape_audit_details_block(raw_details)
    line = f"## [{ts}] {safe_tool} | {safe_summary}\n\n```json\n{safe_details}\n```\n\n"
    daily = vault_path / "logs" / f"{ts[:10]}.md"
    root_real = _resolved_vault_root(vault_path)
    # Exclusive header seed, then append — never exists()+write_text (truncate).
    # lstat before skip-or-append so log.md/daily cannot follow into shop.
    for dest, header in (
        (vault_path / "log.md", _LOG_HEADER),
        (daily, f"# {ts[:10]} Minni Audit\n\n"),
    ):
        _reject_symlink_or_escape(dest, root_real, dest.name)
        _seed_exclusive_file(dest, header)
        _append_regular_file(dest, line)


def validate_handoff_packet(from_agent: str, to_agent: str, packet: Any) -> tuple[Optional[dict], Optional[str]]:
    if not isinstance(packet, dict):
        return None, "packet must be an object"
    normalized = dict(packet)
    normalized.setdefault("from_agent", from_agent)
    normalized.setdefault("to_agent", to_agent)
    normalized.setdefault("created_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    normalized.setdefault("trace_id", str(uuid.uuid4()))
    normalized.setdefault("lease_id", f"handoff-{uuid.uuid4().hex[:16]}")
    normalized.setdefault("requires_ack", True)
    normalized.setdefault("expires_at", iso_from_epoch(time.time() + 24 * 3600))

    required = {
        "from_agent": str,
        "to_agent": str,
        "kind": str,
        "task": str,
        "envelope": str,
        "wikilink_refs": list,
        "trace_id": str,
        "created_at": str,
        "lease_id": str,
        "requires_ack": bool,
        "expires_at": str,
    }
    for key, typ in required.items():
        if key not in normalized:
            return None, f"{key} is required"
        if not isinstance(normalized[key], typ):
            return None, f"{key} must be {typ.__name__}"
        if typ is str and not normalized[key].strip():
            return None, f"{key} must not be empty"
    if normalized["from_agent"] != from_agent:
        return None, "from_agent must match params.from_agent"
    if normalized["to_agent"] != to_agent:
        return None, "to_agent must match params.to_agent"
    if normalized["kind"] not in HANDOFF_KINDS:
        return None, f"kind must be one of {sorted(HANDOFF_KINDS)}"
    if not all(isinstance(ref, str) and ref.strip() for ref in normalized["wikilink_refs"]):
        return None, "wikilink_refs must be a list of strings"
    if "expires_at" in normalized and normalized["expires_at"] is not None and not isinstance(normalized["expires_at"], str):
        return None, "expires_at must be a string"
    return normalized, None


def _yaml_scalar_clean(value: Any) -> str:
    clean = re.sub(r"[\r\n\t]+", " ", str(value or "")).strip()
    return json.dumps(clean, ensure_ascii=False)


def compile_handoff_page(sender_vault: Path, packet: dict, stamp: str) -> Optional[Path]:
    if packet.get("kind") != "handoff":
        return None
    title = re.sub(r"[\r\n\t]+", " ", str(packet.get("task") or "")).strip()
    yaml_title = json.dumps(title, ensure_ascii=False)
    from_ag = re.sub(r"[\r\n\t]+", " ", str(packet.get("from_agent") or "")).strip()
    to_ag = re.sub(r"[\r\n\t]+", " ", str(packet.get("to_agent") or "")).strip()
    trace_val = re.sub(r"[\r\n\t]+", " ", str(packet.get("trace_id") or "")).strip()
    created_val = re.sub(r"[\r\n\t]+", " ", str(packet.get("created_at") or "")).strip()
    envelope_str = str(packet.get("envelope") or "")
    max_ticks = max((len(m.group(0)) for m in re.finditer(r"`+", envelope_str)), default=0)
    fence = "`" * max(3, max_ticks + 1)

    page_path = sender_vault / "wiki" / "handoffs" / _handoff_wiki_filename(packet, stamp)
    refs = "\n".join(
        f"- [[{re.sub(r'[\\r\\n\\t]+', ' ', str(ref)).strip().removesuffix('.md')}]]"
        for ref in packet.get("wikilink_refs", [])
    )
    page = (
        "---\n"
        f"title: {yaml_title}\n"
        "type: handoff\n"
        "status: accepted\n"
        "privacy: safe\n"
        f"from_agent: {_yaml_scalar_clean(from_ag)}\n"
        f"to_agent: {_yaml_scalar_clean(to_ag)}\n"
        f"trace_id: {_yaml_scalar_clean(trace_val)}\n"
        f"created: {_yaml_scalar_clean(created_val)}\n"
        "---\n\n"
        f"# {title}\n\n"
        f"From: `{from_ag}`\n\n"
        f"To: `{to_ag}`\n\n"
        "## Envelope\n\n"
        f"{fence}xml\n{envelope_str}\n{fence}\n\n"
        "## Wikilink References\n\n"
        f"{refs or '- None'}\n"
    )
    from minni.afm_writer import _atomic_write_text

    _atomic_write_text(page_path, page)
    return page_path


@dataclass(frozen=True)
class HandoffContext:
    make_error: Callable[[int, str, Any], dict]
    make_response: Callable[[Any, Any], dict]
    handler_principal: Callable[..., tuple[Any, Optional[dict]]]
    lazy_writeback: Callable[[], Any]
    increment_request_count: Callable[[], None] | None = None
    store_handoff_lease: Callable[[dict, Path, Path], bool] | None = None
    agent_vault: Callable[[str], tuple[Path, bool]] = agent_vault
    known_agent_vaults: Callable[[], list[Path]] = known_agent_vaults
    ensure_handoff_vault: Callable[[Path], None] = ensure_handoff_vault
    write_json: Callable[[Path, dict], None] = write_json
    append_handoff_audit: Callable[[Path, str, str, dict], None] = append_handoff_audit
    validate_handoff_packet: Callable[[str, str, Any], tuple[Optional[dict], Optional[str]]] = validate_handoff_packet
    compile_handoff_page: Callable[[Path, dict, str], Optional[Path]] = compile_handoff_page
    redact_value: Callable[[Any], tuple[Any, bool]] = redact_value
    slugify: Callable[[str], str] = slugify
    parse_iso_ts: Callable[[Optional[str]], Optional[float]] = parse_iso_ts
    iso_from_epoch: Callable[[float], str] = iso_from_epoch
    logger: logging.Logger = logger


def handle_daemon_handoff(params: dict, request_id: Any, context: HandoffContext) -> dict:
    """Validate, redact, and mediate an agent-to-agent inbox handoff."""
    if context.increment_request_count is not None:
        context.increment_request_count()

    from minni.principal import (
        _canonical_live_vault_root,
        canonicalize_agent_id,
        from_operator_config,
        validate_agent_id,
    )

    from_agent = str(params.get("from_agent", "")).strip()
    to_agent = str(params.get("to_agent", "")).strip()
    if not from_agent or not to_agent:
        return context.make_error(-32602, "from_agent and to_agent are required", request_id)
    try:
        raw_to_agent = validate_agent_id(to_agent)
        to_agent = canonicalize_agent_id(raw_to_agent)
    except ValueError as exc:
        return context.make_error(-32602, f"invalid to_agent: {exc}", request_id)

    # G11: EffectivePrincipal stamp for the handoff path (from_agent is the identity
    # claim for the packet originator). Mismatch is rejected before any vault creation,
    # redaction, or cross-agent delivery. This closes the last public RPC that carried
    # an unauthenticated agent identity claim. (to_agent is a destination, not a
    # self-claim; it is validated by the consent contract in later G items.)
    principal, err = context.handler_principal(params, request_id, claim_key="from_agent")
    if err:
        return err
    # Use the stamped value for any attribution inside this handler (future G items
    # will thread the full EffectivePrincipal object).
    from_agent = principal.agent_id

    from minni.principal import is_agent_uninstalled, make_capability_denied_error

    if is_agent_uninstalled(from_agent):
        return make_capability_denied_error(
            "handoff",
            "handoff_send",
            request_id,
            principal_id=from_agent,
            deny_reason="agent_uninstalled",
        )
    if is_agent_uninstalled(to_agent) or is_agent_uninstalled(raw_to_agent):
        return make_capability_denied_error(
            "handoff",
            "handoff_send",
            request_id,
            principal_id=to_agent,
            deny_reason="agent_uninstalled",
        )

    raw_packet = params.get("packet")
    if (
        isinstance(raw_packet, dict)
        and raw_packet.get("to_agent") == raw_to_agent
        and to_agent != raw_to_agent
    ):
        raw_packet = {**raw_packet, "to_agent": to_agent}

    packet, error = context.validate_handoff_packet(from_agent, to_agent, raw_packet)
    if error:
        return context.make_error(-32602, error, request_id)
    packet["to_agent"] = to_agent

    redacted_packet, redacted = context.redact_value(packet)
    redacted_packet["to_agent"] = to_agent
    sender_vault, sender_explicit = context.agent_vault(from_agent)
    recipient_vault, recipient_explicit = context.agent_vault(to_agent)

    # G12: after G11 principal stamp, verify sender_vault is inside the sender's
    # allowed_vault_roots, and verify recipient_vault is authorized for to_agent
    # (either inside sender's allowed_vault_roots for same-agent/operator, or
    # inside to_agent's authored principal allowed_vault_roots, or non-symlinked
    # under to_agent's canonical vault root when unauthored). Realpath denies
    # .. and symlink escapes to outside roots in every branch.
    if sender_vault.is_symlink() or not principal.allows_vault_root(sender_vault):
        context.logger.warning(
            "vault_root_denied handoff label=sender principal=%s", principal.agent_id
        )
        return context.make_error(
            -32003,
            "vault_root_denied: sender vault outside principal.allowed_vault_roots",
            request_id,
        )

    def _recipient_vault_authorized(vpath: Path) -> bool:
        if vpath.is_symlink():
            return False
        if principal.allows_vault_root(vpath):
            return True
        recipient_principal = from_operator_config(to_agent)
        if recipient_principal is not None:
            return recipient_principal.allows_vault_root(vpath)
        if recipient_explicit:
            home_raw = os.environ.get("MINNI_HOME") or CANONICAL_SOVEREIGN_HOME
            minni_root = Path(os.path.expanduser(str(home_raw))).resolve()
            return vpath.resolve().is_relative_to(minni_root)
        expected = {
            default_agent_vault(to_agent).resolve(),
            _canonical_live_vault_root(to_agent).resolve(),
        }
        return vpath.resolve() in expected

    if not _recipient_vault_authorized(recipient_vault):
        context.logger.warning(
            "vault_root_denied handoff label=recipient principal=%s to_agent=%s",
            principal.agent_id,
            to_agent,
        )
        return context.make_error(
            -32003,
            "vault_root_denied: recipient vault outside principal.allowed_vault_roots",
            request_id,
        )

    # G23: harden wikilink_refs containment — no traversal out of sender's allowed vault/wiki
    # (realpath + is_relative_to + allows_vault_root; symlink-aware)
    wiki_root = sender_vault / "wiki"
    for ref in packet.get("wikilink_refs", []) or []:
        try:
            ref_str = str(ref).strip()
            if not ref_str:
                continue
            # candidate target inside wiki/ (or vault root); reject ../ or absolute escapes
            cand = (wiki_root / ref_str.lstrip("/")).resolve()
            if not cand.is_relative_to(wiki_root.resolve()) or not principal.allows_vault_root(cand):
                context.logger.warning(
                    "wikilink_traversal_denied ref=%s principal=%s",
                    ref_str,
                    principal.agent_id,
                )
                return context.make_error(
                    -32003,
                    "wikilink_traversal_denied: wikilink escapes allowed vault roots (G23)",
                    request_id,
                )
        except Exception:
            # treat resolution failure as deny
            return context.make_error(-32003, "wikilink_traversal_denied: unresolvable ref", request_id)

    lease_id_claim = str(redacted_packet["lease_id"])
    existing_parties, _ = _lease_participants(lease_id_claim, context=context)
    if existing_parties is not None:
        existing_from, existing_to = existing_parties
        if (
            _canon_agent_or_raw(existing_from) != _canon_agent_or_raw(from_agent)
            or _canon_agent_or_raw(existing_to) != _canon_agent_or_raw(to_agent)
        ):
            return context.make_error(
                -32004,
                f"principal_mismatch: handoff lease {lease_id_claim} already belongs to "
                f"'{existing_from}' -> '{existing_to}'",
                request_id,
            )

    create_missing = os.environ.get("MINNI_HANDOFF_CREATE_MISSING_VAULTS", "1").lower() not in {
        "0",
        "false",
        "off",
    }

    if not recipient_explicit and not recipient_vault.exists() and not create_missing:
        if create_missing or sender_explicit:
            context.ensure_handoff_vault(sender_vault)
        return context.make_response({
            "status": "degraded",
            "delivered": False,
            "reason": f"destination vault not found for {to_agent}",
            "from_agent": from_agent,
            "to_agent": to_agent,
            "recipient_vault": str(recipient_vault),
        }, request_id)

    try:
        context.ensure_handoff_vault(sender_vault)
        context.ensure_handoff_vault(recipient_vault)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        suffix = _handoff_packet_filename(redacted_packet, stamp)
        outbox_path = sender_vault / "outbox" / suffix
        inbox_path = recipient_vault / "inbox" / suffix
        context.write_json(outbox_path, redacted_packet)
        context.write_json(inbox_path, redacted_packet)
        if context.store_handoff_lease is not None:
            lease_persisted = context.store_handoff_lease(redacted_packet, inbox_path, outbox_path)
        else:
            lease_persisted = store_handoff_lease(redacted_packet, inbox_path, outbox_path, context)
        page_path = context.compile_handoff_page(sender_vault, redacted_packet, stamp)
        audit_details = {
            "trace_id": redacted_packet["trace_id"],
            "from_agent": from_agent,
            "to_agent": to_agent,
            "kind": redacted_packet["kind"],
            "task": redacted_packet["task"],
            "inbox_path": str(inbox_path),
            "outbox_path": str(outbox_path),
            "handoff_page": str(page_path) if page_path else None,
            "redacted": redacted,
            "lease_id": redacted_packet["lease_id"],
            "expires_at": redacted_packet.get("expires_at"),
            "lease_persisted": lease_persisted,
        }
        context.append_handoff_audit(sender_vault, "handoff_sent", redacted_packet["task"], audit_details)
        context.append_handoff_audit(recipient_vault, "handoff_received", redacted_packet["task"], audit_details)
        status = "ok" if lease_persisted else "degraded"
        return context.make_response({
            "status": status,
            "delivered": True,
            "from_agent": from_agent,
            "to_agent": to_agent,
            "lease_persisted": lease_persisted,
            "reason": None if lease_persisted else "handoff delivered to JSON packets but SQLite lease persistence failed",
            "redacted": redacted,
            "inbox_path": str(inbox_path),
            "outbox_path": str(outbox_path),
            "handoff_page": str(page_path) if page_path else None,
            "trace_id": redacted_packet["trace_id"],
            "lease_id": redacted_packet["lease_id"],
            "expires_at": redacted_packet.get("expires_at"),
        }, request_id)
    except Exception as exc:
        context.logger.exception("daemon.handoff failed")
        return context.make_response({
            "status": "degraded",
            "delivered": False,
            "reason": str(exc),
            "from_agent": from_agent,
            "to_agent": to_agent,
        }, request_id)


_HANDOFF_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_MAX_HANDOFF_PACKET_BYTES = 4 * 1024 * 1024


def _read_regular_handoff_text(path: Path, max_bytes: int = _MAX_HANDOFF_PACKET_BYTES) -> Optional[str]:
    """Read a regular UTF-8 handoff file without following symlinks or blocking on FIFOs."""
    fd: Optional[int] = None
    try:
        fd = os.open(str(path), _HANDOFF_READ_FLAGS)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        remaining = st.st_size + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            return None
        return raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def iter_handoff_files(agent_id: Optional[str] = None, *, context: HandoffContext | None = None):
    agent_vault_fn = context.agent_vault if context is not None else agent_vault
    known_agent_vaults_fn = context.known_agent_vaults if context is not None else known_agent_vaults
    if agent_id:
        vault_candidates = [agent_vault_fn(aid)[0] for aid in sorted(_recipient_scope_for(agent_id))]
        if not vault_candidates:
            vault, _ = agent_vault_fn(agent_id)
            vault_candidates = [vault]
        vaults = list(dict.fromkeys(vault_candidates))
    else:
        vaults = known_agent_vaults_fn()
    for vault in vaults:
        for rel in ("inbox", "outbox"):
            directory = vault / rel
            if not directory.exists():
                continue
            for path in sorted(directory.glob("*.json")):
                raw_text = _read_regular_handoff_text(path)
                if raw_text is None:
                    continue
                try:
                    packet = json.loads(raw_text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(packet, dict):
                    continue
                lease_id = packet.get("lease_id")
                # #231: lease_id is used as a dict/set key downstream (the T3
                # merge in handle_list_pending_handoffs hashes it via
                # `in known_ids` / dict assignment). The file channel is an
                # untrusted, possibly-malformed mirror by design — this loop
                # already tolerates unreadable/non-JSON files, so a
                # non-string lease_id (e.g. corrupted to a list/dict) must be
                # skipped the same way instead of raising TypeError:
                # unhashable type deep in the merge and crashing the whole
                # RPC over one stray file. validate_handoff_packet's own
                # contract already requires lease_id: str for anything this
                # daemon writes.
                if not isinstance(lease_id, str) or not lease_id:
                    continue
                yield vault, path, packet


def write_matching_lease_packets(
    lease_id: str,
    updates: dict,
    *,
    context: HandoffContext | None = None,
) -> list[str]:
    writer = context.write_json if context is not None else write_json
    parse_ts = context.parse_iso_ts if context is not None else parse_iso_ts
    now = time.time()
    changed = []
    for _vault, path, packet in iter_handoff_files(context=context):
        if packet.get("lease_id") != lease_id:
            continue
        if packet.get("ack_status"):
            continue
        expires_at = parse_ts(packet.get("expires_at"))
        if expires_at is not None and expires_at <= now:
            continue
        packet.update(updates)
        writer(path, packet)
        changed.append(str(path))
    return changed


def store_handoff_lease(packet: dict, inbox_path: Path, outbox_path: Path, context: HandoffContext) -> bool:
    """Persist the authoritative handoff lease row while keeping JSON packets."""
    try:
        created_at = context.parse_iso_ts(packet.get("created_at")) or time.time()
        expires_at = context.parse_iso_ts(packet.get("expires_at"))
        status = "pending" if packet.get("requires_ack", True) else "not_required"
        db = context.lazy_writeback().db
        with db.cursor() as c:
            c.execute(
                """INSERT INTO handoff_leases
                   (lease_id, from_agent, to_agent, task, status, contradicts_id,
                    inbox_path, outbox_path, created_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(lease_id) DO UPDATE SET
                     from_agent = excluded.from_agent,
                     to_agent = excluded.to_agent,
                     task = excluded.task,
                     -- #231: a re-sent handoff reusing a lease_id (caller-
                     -- supplied) must re-enter its freshly computed `status`,
                     -- not keep a prior terminal status forever. Left unset
                     -- before, this made a resend-after-ack invisible on
                     -- BOTH channels once _known_lease_ids_for_agent started
                     -- excluding any lease_id the DB has ever seen.
                     status = excluded.status,
                     contradicts_id = excluded.contradicts_id,
                     inbox_path = excluded.inbox_path,
                     outbox_path = excluded.outbox_path,
                     created_at = excluded.created_at,
                     expires_at = excluded.expires_at
                   WHERE handoff_leases.from_agent = excluded.from_agent
                     AND handoff_leases.to_agent = excluded.to_agent""",
                (
                    packet["lease_id"],
                    packet["from_agent"],
                    packet["to_agent"],
                    packet.get("task"),
                    status,
                    packet.get("contradicts_id"),
                    str(inbox_path),
                    str(outbox_path),
                    created_at,
                    expires_at,
                ),
            )
            if c.rowcount and c.rowcount > 0:
                return True
            existing = c.execute(
                "SELECT from_agent, to_agent FROM handoff_leases WHERE lease_id = ?",
                (packet["lease_id"],),
            ).fetchone()
            if existing is None:
                return False
            if (
                _canon_agent_or_raw(existing["from_agent"])
                != _canon_agent_or_raw(packet["from_agent"])
                or _canon_agent_or_raw(existing["to_agent"])
                != _canon_agent_or_raw(packet["to_agent"])
            ):
                return False
            c.execute(
                """UPDATE handoff_leases
                   SET from_agent = ?,
                       to_agent = ?,
                       task = ?,
                       status = ?,
                       contradicts_id = ?,
                       inbox_path = ?,
                       outbox_path = ?,
                       created_at = ?,
                       expires_at = ?
                   WHERE lease_id = ?
                     AND from_agent = ?
                     AND to_agent = ?""",
                (
                    packet["from_agent"],
                    packet["to_agent"],
                    packet.get("task"),
                    status,
                    packet.get("contradicts_id"),
                    str(inbox_path),
                    str(outbox_path),
                    created_at,
                    expires_at,
                    packet["lease_id"],
                    existing["from_agent"],
                    existing["to_agent"],
                ),
            )
            return bool(c.rowcount and c.rowcount > 0)
    except Exception as exc:
        context.logger.warning("Could not persist handoff lease %r: %s", packet.get("lease_id"), exc)
        return False


def update_handoff_lease_status(
    lease_id: str,
    status: str,
    contradicts_id: Any = None,
    *,
    context: HandoffContext,
) -> bool:
    try:
        now = time.time()
        db = context.lazy_writeback().db
        with db.cursor() as c:
            c.execute(
                """UPDATE handoff_leases
                   SET status = CASE WHEN status = 'not_required' THEN 'not_required' ELSE ? END,
                       contradicts_id = COALESCE(?, contradicts_id)
                   WHERE lease_id = ?
                     AND status IN ('pending', 'not_required')
                     AND (expires_at IS NULL OR expires_at > ?)""",
                (status, contradicts_id, lease_id, now),
            )
            return c.rowcount > 0
    except Exception as exc:
        context.logger.warning("Could not update handoff lease %r: %s", lease_id, exc)
        return False


def pending_handoff_leases(agent_id: str, *, context: HandoffContext) -> list[dict]:
    try:
        now = time.time()
        scope = sorted(_recipient_scope_for(agent_id) or {agent_id})
        placeholders = ", ".join("?" for _ in scope)
        db = context.lazy_writeback().db
        with db.cursor() as c:
            rows = c.execute(
                f"""SELECT lease_id, from_agent, to_agent, task, expires_at, inbox_path
                   FROM handoff_leases
                   WHERE to_agent IN ({placeholders})
                     AND status = 'pending'
                     AND (expires_at IS NULL OR expires_at > ?)
                   ORDER BY created_at ASC, lease_id ASC""",
                (*scope, now),
            ).fetchall()
        return [
            {
                "lease_id": row["lease_id"],
                "from_agent": row["from_agent"],
                "to_agent": row["to_agent"],
                "task": row["task"],
                "expires_at": context.iso_from_epoch(row["expires_at"]) if row["expires_at"] is not None else None,
                "path": row["inbox_path"],
            }
            for row in rows
        ]
    except Exception as exc:
        # PLUMB-T7 / #231: never collapse a store failure into "no handoffs".
        context.logger.warning("Could not list SQLite handoff leases for %r: %s", agent_id, exc)
        raise HandoffStoreError(
            f"handoff lease store failed while listing pending leases for {agent_id!r}: {exc}"
        ) from exc


def handoff_lease_status(lease_id: str, *, context: HandoffContext) -> Optional[dict]:
    """Read lease status from SQLite.

    Raises ``HandoffStoreError`` on store failure (does not log — callers that
    poll this in a tight loop, e.g. ``handle_await_handoff``, must rate-limit
    their own diagnostics so a dual-channel wait does not flood WARNING logs).
    """
    try:
        db = context.lazy_writeback().db
        with db.cursor() as c:
            row = c.execute(
                "SELECT lease_id, status FROM handoff_leases WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
        if row is None:
            return None
        return {"lease_id": row["lease_id"], "status": row["status"]}
    except Exception as exc:
        # PLUMB-T7 / #231: None means "unknown lease", not "store is broken".
        raise HandoffStoreError(
            f"handoff lease store failed while reading lease {lease_id!r}: {exc}"
        ) from exc


def lease_to_agent(lease_id: str, *, context: HandoffContext) -> Optional[str]:
    """Recipient (``to_agent``) of a handoff lease: authoritative SQLite row
    first, JSON packets as fallback (leases can exist file-only when SQLite
    persistence degraded). None when the lease is unknown on both channels."""
    try:
        db = context.lazy_writeback().db
        with db.cursor() as c:
            row = c.execute(
                "SELECT to_agent FROM handoff_leases WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
        if row is not None and row["to_agent"]:
            return str(row["to_agent"])
    except Exception as exc:
        context.logger.warning("Could not read lease %r for authz: %s", lease_id, exc)
    for _vault, _path, packet in iter_handoff_files(context=context):
        if packet.get("lease_id") == lease_id and packet.get("to_agent"):
            return str(packet.get("to_agent"))
    return None


def handle_ack_handoff(params: dict, request_id: Any, context: HandoffContext) -> dict:
    lease_id = str(params.get("lease_id", "")).strip()
    status = str(params.get("status", "")).strip()
    if not lease_id:
        return context.make_error(-32602, "lease_id is required", request_id)
    if status not in HANDOFF_ACK_STATUSES:
        return context.make_error(-32602, f"status must be one of {sorted(HANDOFF_ACK_STATUSES)}", request_id)
    # A3 authz (fixes a live incident: co-located session subagents acked and
    # archived other agents' live handoffs): only the lease's RECIPIENT may ack
    # it. The principal is server-stamped (G11) — caller-supplied agent_id is
    # only honoured through the platform_agent_ids / alias machinery, never raw.
    principal, err = context.handler_principal(params, request_id)
    if err:
        return err
    to_agent = lease_to_agent(lease_id, context=context)
    if to_agent is None:
        return context.make_error(-32000, f"No handoff lease found for {lease_id}", request_id)
    allowed_recipients = _recipient_scope_for(principal.agent_id)
    if not _agent_matches_scope(to_agent, principal.agent_id, allowed_recipients):
        return context.make_error(
            -32004,
            f"principal_mismatch: handoff lease {lease_id} is addressed to "
            f"'{to_agent}'; caller principal '{principal.agent_id}' may not ack it",
            request_id,
        )
    contradicts_id = params.get("contradicts_id")
    updates = {
        "ack_status": status,
        "acked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if contradicts_id is not None:
        updates["contradicts_id"] = contradicts_id
    db_changed = update_handoff_lease_status(lease_id, status, contradicts_id, context=context)
    if not db_changed:
        try:
            existing_lease = handoff_lease_status(lease_id, context=context)
        except HandoffStoreError:
            existing_lease = None
        if existing_lease is not None:
            return context.make_error(
                -32009,
                f"handoff lease {lease_id} cannot be acked (status={existing_lease['status']!r} or expired)",
                request_id,
            )
    changed = write_matching_lease_packets(lease_id, updates, context=context)
    if not changed and not db_changed:
        return context.make_error(-32000, f"No handoff lease found for {lease_id}", request_id)
    # B1: an explicit ack is terminal for the file channel — archive the
    # recipient-side inbox copies so they stop re-surfacing at SessionStart.
    # The outbox copy (and the authoritative lease row) keep the ack_status
    # for await_handoff. Rename only, never unlink.
    archived = []
    for changed_path in changed:
        p = Path(changed_path)
        if p.parent.name != "inbox":
            continue
        try:
            from minni.afm_passes.inbox_archive import archive_inbox_file

            new_path = archive_inbox_file(p)
            if new_path:
                archived.append(new_path)
        except Exception as exc:
            context.logger.warning("ack_handoff: archive of %s failed: %s", p, exc)
    return context.make_response({
        "lease_id": lease_id,
        "status": status,
        "updated_paths": changed,
        "archived_paths": archived,
    }, request_id)


def _file_channel_pending_handoffs(agent_id: str, *, context: HandoffContext) -> list[dict]:
    """Pending leases visible only on the JSON packet channel (inbox/outbox)."""
    now = time.time()
    allowed_recipients = _recipient_scope_for(agent_id)
    handoffs = []
    for _vault, path, packet in iter_handoff_files(agent_id, context=context):
        if not _agent_matches_scope(packet.get("to_agent"), agent_id, allowed_recipients):
            continue
        if not packet.get("requires_ack", False):
            continue
        if packet.get("ack_status"):
            continue
        expires_at = context.parse_iso_ts(packet.get("expires_at"))
        if expires_at is not None and expires_at <= now:
            continue
        handoffs.append({
            "lease_id": packet.get("lease_id"),
            "from_agent": packet.get("from_agent"),
            "to_agent": packet.get("to_agent"),
            "task": packet.get("task"),
            "expires_at": packet.get("expires_at"),
            "path": str(path),
        })
    return handoffs


def _file_channel_terminal_ack(lease_id: str, *, context: HandoffContext) -> Optional[dict]:
    """Terminal ack_status from JSON packets, if any (dual-channel await path)."""
    for _vault, _path, packet in iter_handoff_files(context=context):
        if packet.get("lease_id") == lease_id and packet.get("ack_status"):
            return {
                "lease_id": lease_id,
                "status": packet.get("ack_status"),
                "acked_at": packet.get("acked_at"),
            }
    return None


def _known_lease_ids_for_agent(agent_id: str, *, context: HandoffContext) -> set:
    """All lease_ids the DB has ever recorded for this agent, any status.

    Used by the T3 merge below to stop a stale file-channel copy from
    resurrecting a lease the DB already resolved (e.g. acked) as pending
    again. This matters because the ack path (``write_matching_lease_packets``
    -> ``iter_handoff_files`` with no ``agent_id``) sweeps vaults via
    ``known_agent_vaults()``, while the file-channel read path here sweeps via
    ``agent_vault()`` — a vault configured only through the per-agent
    ``MINNI_<AGENT>_VAULT_PATH`` override (not ``MINNI_AGENT_VAULTS`` or a
    ``MINNI_HOME/*-vault`` dir) is visible to the read side but not the ack
    sweep, so its on-disk packet can be missing ``ack_status`` even though the
    DB row is already terminal. Best-effort: a failure here must not turn
    into a harder failure — it only means this extra resurrection guard is
    unavailable, not that the response fails.
    """
    try:
        scope = sorted(_recipient_scope_for(agent_id) or {agent_id})
        placeholders = ", ".join("?" for _ in scope)
        db = context.lazy_writeback().db
        with db.cursor() as c:
            rows = c.execute(
                f"SELECT lease_id FROM handoff_leases WHERE to_agent IN ({placeholders})",
                tuple(scope),
            ).fetchall()
        return {row["lease_id"] for row in rows}
    except Exception as exc:
        # Silent-except-for-a-log: the caller's fallback (pass every
        # file-channel lease through unfiltered) is intentional and must not
        # become a harder failure, but "the resurrection guard is disabled"
        # must still be observable somewhere instead of vanishing.
        context.logger.warning(
            "Could not read known lease ids for %r; resurrection guard unavailable: %s",
            agent_id,
            exc,
        )
        return set()


def handle_list_pending_handoffs(params: dict, request_id: Any, context: HandoffContext) -> dict:
    # G11 / RCM-003/009: EffectivePrincipal stamp + mismatch guard (closes last model-facing agent_id surfaces)
    # Model-supplied agent_id is NEVER trusted; use stamped principal.agent_id for leases/queries.
    principal, err = context.handler_principal(params, request_id)
    if err:
        return err
    agent_id = principal.agent_id
    if not agent_id:
        return context.make_error(-32602, "agent_id is required", request_id)
    store_error: Optional[HandoffStoreError] = None
    try:
        sqlite_handoffs = pending_handoff_leases(agent_id, context=context)
    except HandoffStoreError as exc:
        # Dual-channel: DB blew up — still consult file packets before fail-loud.
        # Empty-on-store-failure would hide live inbox work; empty-on-both is -32000.
        store_error = exc
        sqlite_handoffs = []

    # PLUMB-T3 / #231: always consult the file channel and merge, never
    # early-return on a non-empty DB result. A lease can be file-only (e.g.
    # store_handoff_lease degraded at write time for that one handoff) while
    # the DB holds unrelated healthy leases for the same agent — the old
    # early-return on `if sqlite_handoffs:` made that file-only lease
    # permanently invisible as soon as any other DB lease existed.
    #
    # Merge is a lease_id-keyed dict, DB entries inserted first: (a) a lease
    # present in both channels (the normal case) appears once, with the DB's
    # fields — never twice, even if the file channel itself yields the same
    # lease_id more than once (e.g. a self-handoff writes the identical
    # packet to both its inbox and outbox in the same vault); (b) a lease the
    # DB has already resolved to any non-pending status is excluded from the
    # file channel entirely via `known_ids`, so a stale/un-synced file packet
    # cannot resurrect it as pending (see `_known_lease_ids_for_agent`).
    known_ids = _known_lease_ids_for_agent(agent_id, context=context) | {
        h["lease_id"] for h in sqlite_handoffs
    }
    file_handoffs = _file_channel_pending_handoffs(agent_id, context=context)
    merged: dict = {}
    for h in sqlite_handoffs:
        merged[h["lease_id"]] = h
    for h in file_handoffs:
        if h["lease_id"] in known_ids:
            continue
        merged.setdefault(h["lease_id"], h)
    handoffs = list(merged.values())

    if handoffs:
        if store_error is not None:
            context.logger.warning(
                "list_pending_handoffs: store failed (%s); returning %d file-channel lease(s)",
                store_error,
                len(handoffs),
            )
        return context.make_response({"agent_id": agent_id, "handoffs": handoffs}, request_id)
    if store_error is not None:
        # PLUMB-T7: both channels cannot answer with pending work — not healthy empty.
        return context.make_error(-32000, str(store_error), request_id)
    return context.make_response({"agent_id": agent_id, "handoffs": handoffs}, request_id)


def _principal_allows_cross_handoff(principal: Any) -> bool:
    if principal is None:
        return False
    agent_id = str(getattr(principal, "agent_id", "") or "").strip()
    if agent_id in ("main", "operator"):
        return True
    caps = {str(c) for c in (getattr(principal, "capabilities", None) or [])}
    return bool(caps & {"*", "cross_agent", "govern"})


def _lease_participants(
    lease_id: str, *, context: HandoffContext
) -> tuple[Optional[tuple[str, str]], bool]:
    """Return ``((from_agent, to_agent), db_ok)`` for ``lease_id`` across SQLite + file channel."""
    db_ok = True
    try:
        db = context.lazy_writeback().db
        with db.cursor() as c:
            row = c.execute(
                "SELECT from_agent, to_agent FROM handoff_leases WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
        if row is not None:
            return (str(row["from_agent"] or ""), str(row["to_agent"] or "")), True
    except Exception:
        db_ok = False
    for _vault, _path, packet in iter_handoff_files(context=context):
        if packet.get("lease_id") == lease_id:
            return (
                str(packet.get("from_agent") or ""),
                str(packet.get("to_agent") or ""),
            ), db_ok
    return None, db_ok


async def handle_await_handoff(params: dict, request_id: Any, context: HandoffContext) -> dict:
    lease_id = str(params.get("lease_id", "")).strip()
    if not lease_id:
        return context.make_error(-32602, "lease_id is required", request_id)
    principal, err = context.handler_principal(params, request_id)
    if err:
        return err
    caller_scope = _recipient_scope_for(principal.agent_id)

    def _caller_in_participants(parts: tuple[str, str]) -> bool:
        return _agent_matches_scope(
            parts[0], principal.agent_id, caller_scope
        ) or _agent_matches_scope(parts[1], principal.agent_id, caller_scope)

    cross_allowed = _principal_allows_cross_handoff(principal)
    if not cross_allowed:
        participants, db_ok = _lease_participants(lease_id, context=context)
        if participants is not None:
            if not _caller_in_participants(participants):
                return context.make_error(
                    -32003,
                    f"access_denied: caller principal {principal.agent_id!r} is not "
                    f"authorized to await handoff lease {lease_id!r}",
                    request_id,
                )
        elif db_ok:
            return context.make_error(
                -32003,
                f"access_denied: caller principal {principal.agent_id!r} is not "
                f"authorized to await handoff lease {lease_id!r}",
                request_id,
            )

    timeout_ms = max(0, min(int(params.get("timeout_ms", 30000)), 300000))
    deadline = time.time() + (timeout_ms / 1000.0)
    # Dual-channel: a broken SQLite read must not abort file-channel waiting.
    # store_error tracks the *latest* poll only (cleared on recovery) so a
    # transient blip does not poison a later healthy timeout as -32000.
    # Log once on None→set (and once on recovery); never per-poll.
    store_error: Optional[HandoffStoreError] = None
    while True:
        try:
            lease = handoff_lease_status(lease_id, context=context)
            if store_error is not None:
                context.logger.info(
                    "await_handoff: lease store recovered for %r after prior failure (%s)",
                    lease_id,
                    store_error,
                )
            store_error = None
        except HandoffStoreError as exc:
            if store_error is None:
                context.logger.warning(
                    "await_handoff: lease store failed for %r; polling file channel until deadline: %s",
                    lease_id,
                    exc,
                )
            store_error = exc
            lease = None
        if lease is not None and lease.get("status") not in {None, "pending"}:
            if not cross_allowed:
                participants, _ = _lease_participants(lease_id, context=context)
                if participants is None or not _caller_in_participants(participants):
                    return context.make_error(
                        -32003,
                        f"access_denied: caller principal {principal.agent_id!r} is not "
                        f"authorized to await handoff lease {lease_id!r}",
                        request_id,
                    )
            return context.make_response({
                "lease_id": lease_id,
                "status": lease.get("status"),
            }, request_id)
        file_ack = _file_channel_terminal_ack(lease_id, context=context)
        if file_ack is not None:
            if not cross_allowed:
                participants, _ = _lease_participants(lease_id, context=context)
                if participants is None or not _caller_in_participants(participants):
                    return context.make_error(
                        -32003,
                        f"access_denied: caller principal {principal.agent_id!r} is not "
                        f"authorized to await handoff lease {lease_id!r}",
                        request_id,
                    )
            return context.make_response(file_ack, request_id)
        if time.time() >= deadline:
            if store_error is not None:
                return context.make_error(-32000, str(store_error), request_id)
            return context.make_response({"lease_id": lease_id, "status": "timeout"}, request_id)
        await asyncio.sleep(0.05)
