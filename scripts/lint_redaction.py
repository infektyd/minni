#!/usr/bin/env python3
"""Fast AST/source lint enforcing a single redaction engine across Minni.

Fails if any file outside the canonical redaction modules defines a regex-based
secret or home-path redaction call (regardless of function name or arrow-function
syntax):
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

# Secret / home-path regex markers that must never appear in hand-rolled
# re.sub / .replace calls outside CANONICAL_FILES.
_SECRET_OR_PATH_MARKER_RE = re.compile(
    r"(?:"
    r"\\?/Users\\?/|\\?/Volumes\\?/|\\?/home\\?/|\\?/private\\?/|"
    r"\\?/(?:Users|Volumes|private|home)\b|"
    r"\(\?:Users\|Volumes|"
    r"\.fmadapter|"
    r"proxy-authorization|x-api-key|api\[-_\]\?key|api_key|api-key|apikey|"
    r"access\[-_\]\?token|secret\[-_\]\?key|private\[ _-\]\?key|"
    r"PRIVATE\s*KEY|bearer\\s\+|"
    r"\\bsk-|\\bgh\[|\\bgh\[p\]_|\\bgh" + r"p_|\\bgithub" + r"_pat_|\\bAKIA|\\bxox\[|\\bgl" + r"pat-"
    r")",
    re.IGNORECASE,
)

_TS_FUNC_DECL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+(\w*redact\w*)\s*\(",
    re.IGNORECASE,
)
_TS_REGEX_REDACT_RE = re.compile(
    r"\.replace\(\s*/(?:.*?(?:Users|Volumes|private|home|fmadapter|api|password|secret|token|bearer|PRIVATE KEY|sk-|gh\[|AKIA|xox))|new\s+RegExp\(",
    re.IGNORECASE,
)
_TS_INLINE_REPLACE_RE = re.compile(r"\.replace\(\s*/([^/\n]+)/[gimsuy]*\s*,")


def _py_str_const(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_re_sub_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "sub":
        if isinstance(func.value, ast.Name) and func.value.id == "re":
            return True
    return False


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
    seen_lines: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if "redact" in node.name.lower() and (rel, node.name) not in ALLOWED_NON_REGEX_HELPERS:
                end_lineno = getattr(node, "end_lineno", node.lineno)
                body_src = "\n".join(lines[node.lineno - 1 : end_lineno])
                if _PY_REGEX_CALL_RE.search(body_src):
                    violations.append(
                        f"{rel}:{node.lineno}: duplicate regex-based redactor `{node.name}` "
                        f"(delegate to minni.redaction instead)"
                    )
                    seen_lines.add(node.lineno)
        elif isinstance(node, ast.Call) and _is_re_sub_call(node) and node.args:
            pattern_str = _py_str_const(node.args[0])
            if pattern_str and _SECRET_OR_PATH_MARKER_RE.search(pattern_str):
                if node.lineno not in seen_lines:
                    violations.append(
                        f"{rel}:{node.lineno}: hand-rolled secret/path re.sub "
                        f"(delegate to minni.redaction instead)"
                    )
                    seen_lines.add(node.lineno)
    return violations


def check_ts_file(path: Path, rel: str) -> list[str]:
    if rel in CANONICAL_FILES:
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    violations: list[str] = []
    seen_lines: set[int] = set()
    i = 0
    while i < len(lines):
        m = _TS_FUNC_DECL_RE.match(lines[i])
        if not m:
            i += 1
            continue
        func_name = m.group(1)
        start_line = i + 1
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
            seen_lines.add(start_line)
        i = j

    # Also scan every .replace(/.../, ...) call across the file so non-`redact*`
    # functions (e.g. safeError) and arrow functions (e.g. const redactLocal = ...)
    # cannot re-introduce hand-rolled secret/home-path regexes.
    for lineno, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if stripped.startswith("//") or stripped.startswith("*"):
            continue
        for rm in _TS_INLINE_REPLACE_RE.finditer(line):
            pat = rm.group(1)
            if _SECRET_OR_PATH_MARKER_RE.search(pat) and lineno not in seen_lines:
                violations.append(
                    f"{rel}:{lineno}: hand-rolled secret/path .replace() "
                    f"(delegate to plugins/minni/src/redaction.ts instead)"
                )
                seen_lines.add(lineno)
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
