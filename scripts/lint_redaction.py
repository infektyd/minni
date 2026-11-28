#!/usr/bin/env python3
"""Fast AST/source lint enforcing a single redaction engine across Minni.

Fails if any file outside the canonical redaction modules defines a regex-based
secret or path redaction function:
  - src/minni/redaction.py (canonical Python engine)
  - src/minni/minnid_runtime/redaction.py (re-export shim)
  - plugins/minni/src/redaction.ts (canonical TypeScript engine)

Thin delegating wrappers (calling ``redact_text``/``redact_secrets``/``redact_paths``/
``redact_home_prefix`` or ``redactText``/``redactValue``) and non-regex governance
helpers (``redact_candidate_judge`` in ``afm.py``, ``redact_health_report_for_recovery``
in ``health.py``) are permitted.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CANONICAL_FILES = {
    "src/minni/redaction.py",
    "src/minni/minnid_runtime/redaction.py",
    "plugins/minni/src/redaction.ts",
}

ALLOWED_NON_REGEX_HELPERS = {
    ("src/minni/minnid_runtime/afm.py", "redact_candidate_judge"),
    ("src/minni/minnid_runtime/health.py", "redact_health_report_for_recovery"),
}

_PY_REGEX_CALL_RE = re.compile(r"\bre\.sub\b|\._?[A-Z0-9_]+_RE\.sub\b|\b_?[A-Z0-9_]+\.sub\(")
_TS_FUNC_DECL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+(\w*redact\w*)\s*\(",
    re.IGNORECASE,
)
_TS_REGEX_REDACT_RE = re.compile(
    r"\.replace\(\s*/(?:.*?(?:Users|Volumes|private|home|fmadapter|api|password|secret|token|bearer|PRIVATE KEY|sk-|gh\[|AKIA|xox))|new\s+RegExp\(",
    re.IGNORECASE,
)


def check_python_file(path: Path, rel: str) -> list[str]:
    if rel in CANONICAL_FILES:
        return []
    text = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError as exc:
        return [f"{rel}:{exc.lineno}: syntax error while linting redaction: {exc.msg}"]
    lines = text.splitlines()
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if "redact" not in node.name.lower():
                continue
            if (rel, node.name) in ALLOWED_NON_REGEX_HELPERS:
                continue
            end_lineno = getattr(node, "end_lineno", node.lineno)
            body_src = "\n".join(lines[node.lineno - 1 : end_lineno])
            if _PY_REGEX_CALL_RE.search(body_src):
                violations.append(
                    f"{rel}:{node.lineno}: duplicate regex-based redactor `{node.name}` "
                    f"(delegate to minni.redaction instead)"
                )
    return violations


def check_ts_file(path: Path, rel: str) -> list[str]:
    if rel in CANONICAL_FILES:
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    violations: list[str] = []
    i = 0
    while i < len(lines):
        m = _TS_FUNC_DECL_RE.match(lines[i])
        if not m:
            i += 1
            continue
        func_name = m.group(1)
        start_line = i + 1
        # Scan balanced braces for the function body.
        depth = 0
        seen_brace = False
        body_lines: list[str] = []
        j = i
        while j < len(lines):
            line = lines[j]
            body_lines.append(line)
            for ch in line:
                if ch == "{":
                    depth += 1
                    seen_brace = True
                elif ch == "}":
                    depth -= 1
            j += 1
            if seen_brace and depth <= 0:
                break
        body_src = "\n".join(body_lines)
        if _TS_REGEX_REDACT_RE.search(body_src):
            violations.append(
                f"{rel}:{start_line}: duplicate regex-based redactor `{func_name}` "
                f"(delegate to plugins/minni/src/redaction.ts instead)"
            )
        i = j
    return violations


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "--check-file":
        target = Path(argv[1]).resolve()
        rel = argv[1]
        if target.suffix == ".py":
            violations = check_python_file(target, rel)
        else:
            violations = check_ts_file(target, rel)
    else:
        violations = []
        for py_root in (ROOT / "src" / "minni", ROOT / "scripts"):
            for path in sorted(py_root.rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                if rel == "scripts/lint_redaction.py":
                    continue
                violations.extend(check_python_file(path, rel))
        ts_root = ROOT / "plugins" / "minni" / "src"
        for path in sorted(ts_root.rglob("*.ts")):
            rel = path.relative_to(ROOT).as_posix()
            violations.extend(check_ts_file(path, rel))

    if violations:
        for v in violations:
            print(f"lint_redaction: {v}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
