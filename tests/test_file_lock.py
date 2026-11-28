"""Tests for shared user-space lockfile primitives (`minni.file_lock`) and cross-language interop."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import pytest

from minni import afm_provider
from minni.file_lock import (
    FileLockBusyError,
    dir_lock,
    file_lock,
    read_process_start_marker,
)

pytestmark = pytest.mark.gate

REPO_ROOT = Path(__file__).resolve().parent.parent
FILE_LOCK_JS = REPO_ROOT / "plugins" / "minni" / "dist" / "file-lock.js"


def _spawn_python_holder(lock_path: Path) -> subprocess.Popen[str]:
    script = (
        "import sys, time\n"
        "from minni.file_lock import file_lock\n"
        f"with file_lock({str(lock_path)!r}, timeout_s=2.0):\n"
        "    sys.stdout.write('HELD\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(60)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert "HELD" in line, f"holder failed to acquire: {proc.stderr.read() if proc.stderr else ''}"
    return proc


def test_file_lock_fails_closed_on_live_holder_and_reclaims_sigkill(tmp_path: Path) -> None:
    lock_path = tmp_path / "resource.lock"
    proc = _spawn_python_holder(lock_path)
    try:
        owner = json.loads(lock_path.read_text(encoding="utf-8"))
        assert owner["pid"] == proc.pid
        assert isinstance(owner["nonce"], str) and owner["nonce"]
        assert owner.get("processStartMarker")

        # Age mtime well past stale_s — live holder must NEVER be broken.
        old = time.time() - 60.0
        os.utime(lock_path, (old, old))

        ran = False
        with pytest.raises(FileLockBusyError):
            with file_lock(lock_path, timeout_s=0.1, stale_s=0.5, poll_s=0.01):
                ran = True
        assert ran is False

        # SIGKILL holder -> next acquirer reclaims cleanly.
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=5)

        reclaimed = False
        with file_lock(lock_path, timeout_s=0.5, stale_s=60.0):
            reclaimed = True
        assert reclaimed is True
        assert not lock_path.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_file_lock_reclaims_pid_reuse_via_start_marker_mismatch(tmp_path: Path) -> None:
    lock_path = tmp_path / "reuse.lock"
    real_marker = read_process_start_marker(os.getpid())
    assert real_marker, "host must supply processStartMarker"

    lock_path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "nonce": "prior-incarnation",
                "acquiredAt": "2026-11-28T00:00:00.000Z",
                "processStartMarker": "Thu Jan  1 00:00:00 1970",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    entered = False
    with file_lock(lock_path, timeout_s=0.5, stale_s=60.0) as owner:
        entered = True
        assert owner["processStartMarker"] == real_marker
        assert owner["nonce"] != "prior-incarnation"
    assert entered is True
    assert not lock_path.exists()


def test_afm_provider_skips_write_instead_of_running_unlocked_when_lock_busy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_file = tmp_path / "afm-probe-cache.json"
    lock_path = Path(str(cache_file) + ".lock")
    monkeypatch.setenv("MINNI_AFM_PROBE_CACHE", str(cache_file))

    proc = _spawn_python_holder(lock_path)
    try:
        ran = False

        def _mutate() -> None:
            nonlocal ran
            ran = True

        afm_provider._with_probe_cache_file_lock(_mutate)
        assert ran is False, "must skip best-effort cache persistence instead of running unlocked"
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_dir_lock_fails_closed_and_cleans_up(tmp_path: Path) -> None:
    lock_dir = tmp_path / "cursors.lock"
    with dir_lock(lock_dir, timeout_s=0.5) as acquired:
        assert acquired == lock_dir
        assert lock_dir.is_dir()
        with pytest.raises(FileLockBusyError):
            with dir_lock(lock_dir, timeout_s=0.08, poll_s=0.01):
                pass
    assert not lock_dir.exists()


def test_cross_language_ts_holder_blocks_python_and_sigkill_is_reclaimed(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node or not FILE_LOCK_JS.exists():
        pytest.skip("node or built plugins/minni/dist/file-lock.js not available")

    lock_path = tmp_path / "shared-ts-py.lock"
    script = (
        f"const {{ withFileLock }} = await import({str(FILE_LOCK_JS)!r});\n"
        f"await withFileLock({str(lock_path)!r}, async () => {{\n"
        "  process.stdout.write('HELD\\n');\n"
        "  setInterval(() => {}, 1000);\n"
        "  await new Promise(() => {});\n"
        "}, { timeoutMs: 2000 });\n"
    )
    proc = subprocess.Popen(
        [node, "--input-type=module", "-e", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert "HELD" in line, f"node holder failed: {proc.stderr.read() if proc.stderr else ''}"

        with pytest.raises(FileLockBusyError):
            with file_lock(lock_path, timeout_s=0.12, poll_s=0.01):
                pass

        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=5)

        ran = False
        with file_lock(lock_path, timeout_s=0.5):
            ran = True
        assert ran is True
        assert not lock_path.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
