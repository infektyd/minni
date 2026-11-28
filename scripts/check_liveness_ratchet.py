#!/usr/bin/env python3
"""Shrinking ratchet preventing new bare `kill(pid, 0)` liveness checks.

Tracks existing `os.kill(..., 0)` and `process.kill(..., 0)` call counts per file
in ``scripts/liveness-baseline.txt``. Fails if any file exceeds its recorded count
or if a new file introduces a bare `kill(pid, 0)` call without updating the
baseline (new code should use the shared process-start-marker liveness helpers in
``file_lock.py`` / ``file-lock.ts`` / ``config.ts``).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = ROOT / "scripts" / "liveness-baseline.txt"

_PY_KILL_RE = re.compile(r"\bos\.kill\([^,]+,\s*0\)")
_TS_KILL_RE = re.compile(r"\bprocess\.kill\([^,]+,\s*0\)")


def load_baseline() -> dict[str, int]:
    counts: dict[str, int] = {}
    if not BASELINE_PATH.exists():
        return counts
    for raw_line in BASELINE_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        rel, sep, num = line.rpartition(":")
        if not sep:
            raise ValueError(f"malformed baseline line: {raw_line!r}")
        counts[rel.strip()] = int(num.strip())
    return counts


def scan_repo() -> dict[str, int]:
    found: dict[str, int] = {}
    for py_root in (ROOT / "src" / "minni", ROOT / "scripts"):
        for path in sorted(py_root.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if rel == "scripts/check_liveness_ratchet.py":
                continue
            count = len(_PY_KILL_RE.findall(path.read_text(encoding="utf-8")))
            if count:
                found[rel] = count
    ts_root = ROOT / "plugins" / "minni" / "src"
    for path in sorted(ts_root.rglob("*.ts")):
        rel = path.relative_to(ROOT).as_posix()
        count = len(_TS_KILL_RE.findall(path.read_text(encoding="utf-8")))
        if count:
            found[rel] = count
    return found


def main() -> int:
    baseline = load_baseline()
    actual = scan_repo()
    violations: list[str] = []
    for rel, count in sorted(actual.items()):
        allowed = baseline.get(rel, 0)
        if count > allowed:
            violations.append(
                f"{rel}: found {count} kill(pid, 0) call(s), baseline allows {allowed}"
            )
    if violations:
        for v in violations:
            print(f"check_liveness_ratchet: {v}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
