"""Canonical secret and local-path redaction engine for Minni (Python surface).

Stdlib-only so eagerly imported modules (``today_digest.py``, ``minnid.py``,
``wire/cutover.py``, ``scripts/``) can depend on it without pulling ML or YAML
dependencies. Mirrored by ``plugins/minni/src/redaction.ts`` and pinned across
both runtimes by ``tests/fixtures/redaction_corpus.json``.
"""

from __future__ import annotations

import re
from typing import Any

# Common TypeScript/Python primitive type names that must not be falsely
# scrubbed in type annotations like `token: string | number | boolean`.
_TYPE_KEYWORD_GUARD = (
    r"(?!(?:string|number|boolean|null|undefined|unknown|any|void|never|object|"
    r"int|str|bool|float|bytes|None)\b)"
)

# Label + assignment (unquoted value), JSON-quoted forms, Authorization header,
# and PEM private-key blocks.
SECRET_PATTERNS = [
    re.compile(
        r"(?i)\b(x-api-key|api[_-]?key|apikey|password|secret(?:[_-]?key)?|credential|private[_ -]?key)\b\s*[:=]\s*"
        + _TYPE_KEYWORD_GUARD
        + r"([^\s,;<>\"']+)"
    ),
    re.compile(
        r"(?i)\b(bearer|access[_-]?token|refresh[_-]?token|token)\b\s*[:=]\s*"
        + _TYPE_KEYWORD_GUARD
        + r"([^\s,;<>\"']+)"
    ),
    # JSON-quoted forms: "api_key": "value" / "password": "..."
    re.compile(
        r'(?i)("?)(x-api-key|api[_-]?key|apikey|password|secret(?:[_-]?key)?|credential|private[_ -]?key)\1\s*:\s*"([^"]+)"'
    ),
    re.compile(
        r'(?i)("?)(bearer|access[_-]?token|refresh[_-]?token|token)\1\s*:\s*"([^"]+)"'
    ),
    # Authorization header: Authorization: Bearer <tok> / Basic <tok> / <tok>
    re.compile(
        r"(?i)\b(authorization|proxy-authorization)\b\s*[:=]\s*(?:(?:bearer|basic|token)\s+)?"
        + _TYPE_KEYWORD_GUARD
        + r"([^\s,;<>\"']+)"
    ),
    re.compile(
        r'(?i)("?)(authorization|proxy-authorization)\1\s*:\s*"(?:(?:bearer|basic|token)\s+)?([^"]+)"'
    ),
    re.compile(
        r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
]

# Standalone `Bearer <token>`: requires at least one digit or token punctuation
# character so prose like "bearer of bad news" is untouched.
STANDALONE_BEARER_PATTERN = re.compile(
    r"(?i)\b(bearer)\s+(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])([A-Za-z0-9._~+/=-]{6,})"
)

# Bare high-entropy provider tokens (no keyword required). Length floors
# avoid false hits on short English (e.g. "sk-learn"). Not exhaustive.
BARE_TOKEN_PATTERNS = [
    # OpenAI / Anthropic style sk-... (>=16 trailing key chars)
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    # GitHub classic / fine-grained
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgithub[_]pat_[A-Za-z0-9_]{20,}\b"),
    # AWS access key id (AKIA / ASIA)
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # Slack tokens
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    # Google API keys
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    # GitLab personal access tokens
    re.compile(r"\bgl[p]at-[A-Za-z0-9_-]{10,}\b"),
]

# macOS layouts + Linux/Docker home + /var/folders + Windows drive paths (not bare /tmp).
LOCAL_PATH_PATTERN = re.compile(
    r"(?<!\w)(?:/[U]sers/[^ \n\r\t\"'<>),]+|/Volumes/[^ \n\r\t\"'<>),]+|"
    r"/private/[^ \n\r\t\"'<>),]+|/[h]ome/[^ \n\r\t\"'<>),]+|"
    r"/var/folders/[^ \n\r\t\"'<>),]+|\b[A-Za-z]:[\\/][^ \n\r\t\"'<>),;]+)"
)

ADAPTER_PATH_PATTERN = re.compile(r"[^\s\"'<>),]+\.fmadapter\b")

# Optional caller-scoped patterns (kept centralized here so no other module
# defines duplicate secret/path regexes).
_HOME_PREFIX_PATTERN = re.compile(r"/(?:[U]sers|[h]ome)/[^/\s\"'`:)]+")
_TMP_PATH_PATTERN = re.compile(r"(?<!\w)/tmp/[^ \n\r\t\"'<>),]+")
_EXTRA_SYSTEM_PATH_PATTERN = re.compile(
    r"(?<!\w)(?:/var/[^ \n\r\t\"'<>),]+|/Library/[^ \n\r\t\"'<>),]+|\b[A-Za-z]:[\\/][^ \n\r\t\"'<>),]+)"
)
_SHORT_SK_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")
_COMPACT_KEY_ASSIGN_PATTERN = re.compile(
    r"(?i)\b(x-api-key|api[-_]?key|apikey|access[-_]?token|secret[-_]?key)\b[\"']?\s*[:=]\s*[\"']?[^\s\"',;)]+"
)

# CLI / config / URL credential forms (used by wire/cutover.py).
_CLI_BEARER_BASIC_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_CLI_URL_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@")
_CLI_INLINE_KV_RE = re.compile(
    r"(?i)(--?(?:token|api[-_]?key|secret|password|passwd|credential|auth|bearer)[=:])(\S+)"
)
_CLI_URL_QUERY_RE = re.compile(
    r"(?i)([?&](?:token|api[-_]?key|secret|password|passwd|credential|auth|key|access_token)=)([^&#\s]+)"
)
_CLI_ENV_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD|PASSWD|CREDENTIAL|AUTH)[A-Za-z0-9_]*=)(\S+)"
)
_CLI_TOKEN_PREFIX_RE = re.compile(
    r"(?:"
    r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}"
    r"|\b(?:gh[pousr])_[A-Za-z0-9]{12,}"
    r"|\bgithub[_]pat[_][A-Za-z0-9_]{12,}"
    r"|\bxox[baprs]-[A-Za-z0-9-]{10,}"
    r"|\bgl[p]at-[A-Za-z0-9_-]{10,}"
    r"|\bAIza[A-Za-z0-9_-]{20,}"
    r"|\b(?:npm|pypi)[_-][A-Za-z0-9_-]{12,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"
    r")"
)


def _make_secret_sub(placeholder: str):
    def _secret_sub(m: re.Match[str]) -> str:
        # Unquoted assignment: groups (keyword, value) — pattern.groups == 2
        # JSON form: groups (quote?, keyword, value) — pattern.groups == 3
        if m.lastindex and m.lastindex >= 3:
            return f"{m.group(2)}={placeholder}"
        if m.lastindex and m.lastindex >= 2:
            return f"{m.group(1)}={placeholder}"
        return placeholder

    return _secret_sub


def redact_secrets(
    text: str,
    *,
    secret_placeholder: str = "[REDACTED]",
    short_sk_placeholder: str | None = None,
    compact_key_placeholder: str | None = None,
    include_cli_forms: bool = False,
) -> tuple[str, bool]:
    """Scrub secret assignments, JSON-quoted credentials, Bearer tokens, bare
    provider tokens, and PEM private-key blocks."""
    redacted = text
    changed = False

    if include_cli_forms:
        for pat, repl in (
            (_CLI_BEARER_BASIC_RE, rf"\1 {secret_placeholder}"),
            (_CLI_URL_USERINFO_RE, rf"\1{secret_placeholder}@"),
            (_CLI_INLINE_KV_RE, rf"\1{secret_placeholder}"),
            (_CLI_URL_QUERY_RE, rf"\1{secret_placeholder}"),
            (_CLI_ENV_ASSIGN_RE, rf"\1{secret_placeholder}"),
            (_CLI_TOKEN_PREFIX_RE, secret_placeholder),
        ):
            if pat.search(redacted):
                redacted = pat.sub(repl, redacted)
                changed = True

    if compact_key_placeholder is not None and _COMPACT_KEY_ASSIGN_PATTERN.search(redacted):
        redacted = _COMPACT_KEY_ASSIGN_PATTERN.sub(rf"\1={compact_key_placeholder}", redacted)
        changed = True

    sub_fn = _make_secret_sub(secret_placeholder)
    for pattern in SECRET_PATTERNS:
        if pattern.search(redacted):
            if pattern.groups == 0:
                redacted = pattern.sub(secret_placeholder, redacted)
            else:
                redacted = pattern.sub(sub_fn, redacted)
            changed = True

    if STANDALONE_BEARER_PATTERN.search(redacted):
        redacted = STANDALONE_BEARER_PATTERN.sub(
            lambda m: f"{m.group(1)} {secret_placeholder}", redacted
        )
        changed = True

    if short_sk_placeholder is not None and _SHORT_SK_PATTERN.search(redacted):
        redacted = _SHORT_SK_PATTERN.sub(short_sk_placeholder, redacted)
        changed = True

    for pattern in BARE_TOKEN_PATTERNS:
        if pattern.search(redacted):
            redacted = pattern.sub(secret_placeholder, redacted)
            changed = True

    return redacted, changed


def redact_paths(
    text: str,
    *,
    path_placeholder: str = "[REDACTED_PATH]",
    adapter_placeholder: str | None = None,
    include_tmp: bool = False,
    include_extra_system_paths: bool = False,
) -> tuple[str, bool]:
    """Scrub machine-local filesystem paths and ``*.fmadapter`` filenames."""
    redacted = text
    changed = False

    if LOCAL_PATH_PATTERN.search(redacted):
        redacted = LOCAL_PATH_PATTERN.sub(path_placeholder, redacted)
        changed = True

    if include_extra_system_paths and _EXTRA_SYSTEM_PATH_PATTERN.search(redacted):
        redacted = _EXTRA_SYSTEM_PATH_PATTERN.sub(path_placeholder, redacted)
        changed = True

    if include_tmp and _TMP_PATH_PATTERN.search(redacted):
        redacted = _TMP_PATH_PATTERN.sub(path_placeholder, redacted)
        changed = True

    if ADAPTER_PATH_PATTERN.search(redacted):
        redacted = ADAPTER_PATH_PATTERN.sub(
            adapter_placeholder if adapter_placeholder is not None else path_placeholder,
            redacted,
        )
        changed = True

    return redacted, changed


def redact_home_prefix(text: str, *, replacement: str = "~") -> str:
    """Collapse ``/Users/<name>`` and ``/home/<name>`` prefixes to ``~``."""
    return _HOME_PREFIX_PATTERN.sub(replacement, text)


def redact_text(
    text: str,
    *,
    path_placeholder: str = "[REDACTED_PATH]",
    secret_placeholder: str = "[REDACTED]",
    adapter_placeholder: str | None = None,
    short_sk_placeholder: str | None = None,
    compact_key_placeholder: str | None = None,
    include_tmp: bool = False,
    include_extra_system_paths: bool = False,
) -> tuple[str, bool]:
    """Scrub both secrets and local filesystem paths from ``text``."""
    redacted, secret_changed = redact_secrets(
        text,
        secret_placeholder=secret_placeholder,
        short_sk_placeholder=short_sk_placeholder,
        compact_key_placeholder=compact_key_placeholder,
    )
    redacted, path_changed = redact_paths(
        redacted,
        path_placeholder=path_placeholder,
        adapter_placeholder=adapter_placeholder,
        include_tmp=include_tmp,
        include_extra_system_paths=include_extra_system_paths,
    )
    return redacted, secret_changed or path_changed


def redact_value(
    value: Any,
    *,
    path_placeholder: str = "[REDACTED_PATH]",
    secret_placeholder: str = "[REDACTED]",
    adapter_placeholder: str | None = None,
) -> tuple[Any, bool]:
    """Recursively redact strings inside dicts and lists."""
    if isinstance(value, str):
        return redact_text(
            value,
            path_placeholder=path_placeholder,
            secret_placeholder=secret_placeholder,
            adapter_placeholder=adapter_placeholder,
        )
    if isinstance(value, list):
        items = []
        changed = False
        for item in value:
            redacted, item_changed = redact_value(
                item,
                path_placeholder=path_placeholder,
                secret_placeholder=secret_placeholder,
                adapter_placeholder=adapter_placeholder,
            )
            items.append(redacted)
            changed = changed or item_changed
        return items, changed
    if isinstance(value, dict):
        obj = {}
        changed = False
        for key, item in value.items():
            redacted, item_changed = redact_value(
                item,
                path_placeholder=path_placeholder,
                secret_placeholder=secret_placeholder,
                adapter_placeholder=adapter_placeholder,
            )
            obj[key] = redacted
            changed = changed or item_changed
        return obj, changed
    return value, False
