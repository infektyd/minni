"""Cross-process user-space lockfile primitives shared with TypeScript `file-lock.ts`.

Owner-record JSON schema (compatible across Python and TypeScript):
    {
        "pid": <int>,
        "nonce": "<hex>",
        "acquiredAt": "<UTC ISO-8601>",
        "processStartMarker": "<optional OS start marker>"
    }

Stale locks are broken ONLY when:
- owner PID is dead (`ESRCH`),
- `processStartMarker` mismatches (PID reuse), or
- a legacy/corrupt/ownerless lock exceeds `stale_s`.

Breaking uses atomic rename-to-tombstone, verifies the tombstone still holds
the inspected content (restoring via hard link on race), and unlinks on release
only if our own `nonce` is still present. Timeout raises `FileLockBusyError`
and NEVER runs the critical section unlocked.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import time
from typing import Any, Callable, Generator, Optional
import uuid

DEFAULT_FILE_LOCK_TIMEOUT_S = 5.0
DEFAULT_FILE_LOCK_STALE_S = 10.0
DEFAULT_FILE_LOCK_POLL_S = 0.01

_MAX_OWNER_BYTES = 8 * 1024
_PROCESS_START_MARKER_CACHE_TTL_S = 5.0
_process_start_marker_cache: dict[int, tuple[Optional[str], float]] = {}


class FileLockBusyError(TimeoutError):
    """Raised when an exclusive file or directory lock cannot be acquired in time."""

    def __init__(
        self,
        lock_path: str | Path,
        owner: Optional[dict[str, Any]] = None,
        message: Optional[str] = None,
    ) -> None:
        self.lock_path = str(lock_path)
        self.owner = owner
        super().__init__(message or f"Timed out acquiring file lock: {self.lock_path}")


def _utc_now_iso(now_epoch: Optional[float] = None) -> str:
    dt = (
        datetime.fromtimestamp(now_epoch, tz=timezone.utc)
        if now_epoch is not None
        else datetime.now(timezone.utc)
    )
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def is_process_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError as exc:
        return exc.errno == errno.EPERM


def _read_proc_start_marker(pid: int) -> Optional[str]:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    close = raw.rfind(") ")
    if close < 0:
        return None
    trailing = raw[close + 2 :].strip().split()
    if len(trailing) <= 19:
        return None
    starttime = trailing[19]
    if not starttime.isdigit():
        return None
    return starttime


def read_process_start_marker(pid: int) -> Optional[str]:
    """Return OS process-start identity matching `file-lock.ts` (`readProcessStartMarker`)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    from_proc = _read_proc_start_marker(pid)
    if from_proc is not None:
        return from_proc
    if os.path.exists("/proc/self/stat"):
        return None
    now = time.monotonic()
    cached = _process_start_marker_cache.get(pid)
    if cached is not None and cached[1] > now:
        return cached[0]
    marker: Optional[str] = None
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=0.5,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out:
            marker = out
    except (OSError, subprocess.SubprocessError):
        marker = None
    if len(_process_start_marker_cache) > 256:
        _process_start_marker_cache.clear()
    _process_start_marker_cache[pid] = (marker, now + _PROCESS_START_MARKER_CACHE_TTL_S)
    return marker


def parse_file_lock_owner(raw: str) -> Optional[dict[str, Any]]:
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    pid = parsed.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    nonce = parsed.get("nonce")
    if not isinstance(nonce, str):
        op_id = parsed.get("operationId")
        nonce = op_id if isinstance(op_id, str) else ""
    acquired_at = parsed.get("acquiredAt")
    if not isinstance(acquired_at, str):
        acquired_at = ""
    owner: dict[str, Any] = {
        "pid": pid,
        "nonce": nonce,
        "acquiredAt": acquired_at,
    }
    marker = parsed.get("processStartMarker")
    if isinstance(marker, str) and marker:
        owner["processStartMarker"] = marker
    return owner


def owner_looks_live(
    owner: dict[str, Any],
    *,
    check_alive: Callable[[int], bool] = is_process_alive,
    get_start_marker: Callable[[int], Optional[str]] = read_process_start_marker,
) -> tuple[bool, Optional[str]]:
    pid = owner.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or not check_alive(pid):
        return False, "stale_dead"
    marker = owner.get("processStartMarker")
    if isinstance(marker, str) and marker:
        live_marker = get_start_marker(pid)
        if isinstance(live_marker, str) and live_marker and live_marker != marker:
            return False, "stale_pid_reuse"
    return True, None


def _read_lock_file_bounded(lock_path: Path) -> Optional[str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd: Optional[int] = None
    try:
        fd = os.open(lock_path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_OWNER_BYTES:
            return None
        chunks: list[bytes] = []
        remaining = st.st_size
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks).decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _evaluate_staleness(
    raw: Optional[str],
    mtime: float,
    now_epoch: float,
    stale_s: float,
    *,
    check_alive: Callable[[int], bool] = is_process_alive,
    get_start_marker: Callable[[int], Optional[str]] = read_process_start_marker,
) -> tuple[bool, Optional[dict[str, Any]]]:
    if raw is not None:
        owner = parse_file_lock_owner(raw)
        if owner is not None:
            live, _reason = owner_looks_live(
                owner,
                check_alive=check_alive,
                get_start_marker=get_start_marker,
            )
            return (not live), owner
    age = max(0.0, now_epoch - mtime)
    return (age >= stale_s), None


def _break_stale_file_lock(lock_path: Path, inspected_raw: Optional[str]) -> bool:
    tombstone = lock_path.with_name(f"{lock_path.name}.stale-{os.getpid()}-{uuid.uuid4().hex}")
    try:
        os.rename(lock_path, tombstone)
    except OSError:
        return False
    broken = False
    try:
        moved = _read_lock_file_bounded(tombstone)
        if moved == inspected_raw:
            broken = True
        else:
            try:
                os.link(tombstone, lock_path)
            except OSError:
                pass
    finally:
        try:
            os.unlink(tombstone)
        except OSError:
            pass
    return broken


def try_reclaim_stale_file_lock(
    lock_path: str | Path,
    *,
    stale_s: float = DEFAULT_FILE_LOCK_STALE_S,
    now: Optional[float] = None,
    check_alive: Callable[[int], bool] = is_process_alive,
    get_start_marker: Callable[[int], Optional[str]] = read_process_start_marker,
) -> bool:
    """Inspect `lock_path` and atomically reclaim it if stale. Returns True if reclaimed."""
    path = Path(lock_path)
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    raw = _read_lock_file_bounded(path)
    now_epoch = time.time() if now is None else float(now)
    stale, _owner = _evaluate_staleness(
        raw,
        st.st_mtime,
        now_epoch,
        max(0.0, float(stale_s)),
        check_alive=check_alive,
        get_start_marker=get_start_marker,
    )
    if not stale:
        return False
    return _break_stale_file_lock(path, raw)


def _build_owner_record(
    *,
    now: Optional[float] = None,
    get_start_marker: Callable[[int], Optional[str]] = read_process_start_marker,
) -> tuple[dict[str, Any], str]:
    pid = os.getpid()
    marker = get_start_marker(pid)
    owner: dict[str, Any] = {
        "pid": pid,
        "nonce": secrets.token_hex(12),
        "acquiredAt": _utc_now_iso(now),
    }
    if marker:
        owner["processStartMarker"] = marker
    return owner, json.dumps(owner) + "\n"


def _release_file_lock(lock_path: Path, expected_nonce: str) -> None:
    try:
        raw = _read_lock_file_bounded(lock_path)
        if raw is None:
            return
        owner = parse_file_lock_owner(raw)
        if owner is not None and owner.get("nonce") == expected_nonce:
            os.unlink(lock_path)
    except OSError:
        pass


@contextmanager
def file_lock(
    lock_path: str | Path,
    *,
    timeout_s: float = DEFAULT_FILE_LOCK_TIMEOUT_S,
    stale_s: float = DEFAULT_FILE_LOCK_STALE_S,
    poll_s: float = DEFAULT_FILE_LOCK_POLL_S,
    ensure_dir: bool = True,
    check_target: Optional[Callable[[Path], None]] = None,
    check_alive: Callable[[int], bool] = is_process_alive,
    get_start_marker: Callable[[int], Optional[str]] = read_process_start_marker,
) -> Generator[dict[str, Any], None, None]:
    """Acquire an exclusive owner-record lockfile. Raises `FileLockBusyError` on timeout."""
    path = Path(lock_path)
    if ensure_dir:
        path.parent.mkdir(parents=True, exist_ok=True)

    owner, payload = _build_owner_record(get_start_marker=get_start_marker)
    payload_bytes = payload.encode("utf-8")
    create_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    observed_owner: Optional[dict[str, Any]] = None
    acquired = False

    try:
        while True:
            fd: Optional[int] = None
            try:
                if check_target is not None:
                    check_target(path)
                fd = os.open(path, create_flags, 0o600)
                try:
                    written = 0
                    while written < len(payload_bytes):
                        written += os.write(fd, payload_bytes[written:])
                except OSError:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    fd = None
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                    raise
                os.close(fd)
                fd = None
                acquired = True
                break
            except FileExistsError:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(st.st_mode):
                raise FileLockBusyError(
                    path,
                    None,
                    f"Lock path is not a regular file: {path}",
                )
            raw = _read_lock_file_bounded(path)
            stale, current_owner = _evaluate_staleness(
                raw,
                st.st_mtime,
                time.time(),
                max(0.0, float(stale_s)),
                check_alive=check_alive,
                get_start_marker=get_start_marker,
            )
            if current_owner is not None:
                observed_owner = current_owner
            if stale and _break_stale_file_lock(path, raw):
                continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FileLockBusyError(path, observed_owner)
            time.sleep(min(max(0.001, float(poll_s)), remaining))

        yield owner
    finally:
        if acquired:
            _release_file_lock(path, owner["nonce"])


@contextmanager
def dir_lock(
    lock_dir: str | Path,
    *,
    timeout_s: float = DEFAULT_FILE_LOCK_TIMEOUT_S,
    stale_s: float = DEFAULT_FILE_LOCK_STALE_S,
    poll_s: float = DEFAULT_FILE_LOCK_POLL_S,
    ensure_dir: bool = True,
    check_target: Optional[Callable[[Path], None]] = None,
    check_alive: Callable[[int], bool] = is_process_alive,
    get_start_marker: Callable[[int], Optional[str]] = read_process_start_marker,
) -> Generator[Path, None, None]:
    """Acquire an exclusive directory lock (`mkdir` + `owner.json`). Raises `FileLockBusyError`."""
    path = Path(lock_dir)
    if ensure_dir:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    owner_path = path / "owner.json"
    owner, payload = _build_owner_record(get_start_marker=get_start_marker)
    payload_bytes = payload.encode("utf-8")
    create_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    observed_owner: Optional[dict[str, Any]] = None
    acquired = False

    try:
        while True:
            try:
                if check_target is not None:
                    check_target(path)
                os.mkdir(path, 0o700)
                fd: Optional[int] = None
                try:
                    fd = os.open(owner_path, create_flags, 0o600)
                    written = 0
                    while written < len(payload_bytes):
                        written += os.write(fd, payload_bytes[written:])
                    os.close(fd)
                    fd = None
                except OSError:
                    if fd is not None:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    shutil.rmtree(path, ignore_errors=True)
                    raise
                acquired = True
                break
            except FileExistsError:
                pass

            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                raise FileLockBusyError(
                    path,
                    None,
                    f"Lock path is not a directory: {path}",
                )
            raw = _read_lock_file_bounded(owner_path)
            stale, current_owner = _evaluate_staleness(
                raw,
                st.st_mtime,
                time.time(),
                max(0.0, float(stale_s)),
                check_alive=check_alive,
                get_start_marker=get_start_marker,
            )
            if current_owner is not None:
                observed_owner = current_owner
            if stale:
                tombstone = path.with_name(f"{path.name}.stale-{os.getpid()}-{uuid.uuid4().hex}")
                moved = False
                try:
                    os.rename(path, tombstone)
                    moved = True
                except OSError:
                    moved = False
                if moved:
                    moved_raw = _read_lock_file_bounded(tombstone / "owner.json")
                    if moved_raw != raw:
                        try:
                            os.rename(tombstone, path)
                        except OSError:
                            shutil.rmtree(tombstone, ignore_errors=True)
                    else:
                        shutil.rmtree(tombstone, ignore_errors=True)
                        continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FileLockBusyError(path, observed_owner)
            time.sleep(min(max(0.001, float(poll_s)), remaining))

        yield path
    finally:
        if acquired:
            raw = _read_lock_file_bounded(owner_path)
            current = parse_file_lock_owner(raw) if raw is not None else None
            if current is not None and current.get("nonce") == owner["nonce"]:
                release_dir = path.with_name(f"{path.name}.rel-{os.getpid()}-{uuid.uuid4().hex}")
                try:
                    os.rename(path, release_dir)
                    shutil.rmtree(release_dir, ignore_errors=True)
                except OSError:
                    shutil.rmtree(path, ignore_errors=True)
