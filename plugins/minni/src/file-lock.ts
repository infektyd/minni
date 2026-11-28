import { randomBytes, randomUUID } from "node:crypto";
import fs from "node:fs";
import {
  link,
  lstat,
  mkdir,
  open,
  readFile,
  rename,
  rm,
  unlink,
  writeFile,
} from "node:fs/promises";
import path from "node:path";

import { readProcessStartMarker as readPortableProcessStartMarker } from "./config.js";
import { READ_REGULAR_FLAGS } from "./safe-fs.js";

export const DEFAULT_FILE_LOCK_TIMEOUT_MS = 5_000;
export const DEFAULT_FILE_LOCK_STALE_MS = 10_000;
export const DEFAULT_FILE_LOCK_POLL_MS = 10;

export type FileLockStaleReason =
  | "stale_dead"
  | "stale_pid_reuse"
  | "stale_ownerless"
  | "stale_invalid_owner";

/**
 * Cross-process lock owner record shared between TypeScript (`file-lock.ts`)
 * and Python (`minni.file_lock`).
 *
 * `processStartMarker` is the OS process-start identity for `pid` (Linux:
 * `/proc/<pid>/stat` field 22 starttime; macOS: `ps -o lstart=`). A reused PID
 * with a different marker is treated as dead so stale recovery may proceed.
 * Locks with a live PID and matching (or absent) start marker are never broken
 * on age alone.
 */
export interface FileLockOwner {
  pid: number;
  nonce: string;
  acquiredAt: string;
  processStartMarker?: string;
}

export interface FileLockOptions {
  timeoutMs?: number;
  staleMs?: number;
  pollMs?: number;
  ensureDir?: boolean;
  /** Optional containment/path validator invoked before touching `lockPath`. */
  checkTarget?: (lockPath: string) => void;
  /** Test seam invoked after judging a lock stale and before breaking it. */
  beforeBreak?: () => void;
  now?: () => Date;
  isProcessAlive?: (pid: number) => boolean;
  getProcessStartMarker?: (pid: number) => string | undefined;
}

export interface HeldFileLock {
  readonly lockPath: string;
  readonly owner: FileLockOwner;
  release(): void;
}

export class FileLockBusyError extends Error {
  readonly code = "FILE_LOCK_BUSY" as const;
  readonly lockPath: string;
  readonly owner?: FileLockOwner;

  constructor(lockPath: string, owner?: FileLockOwner, message?: string) {
    super(message ?? `Timed out acquiring file lock: ${lockPath}`);
    this.name = "FileLockBusyError";
    this.lockPath = lockPath;
    this.owner = owner;
  }
}

const READ_FLAGS = READ_REGULAR_FLAGS;
const CREATE_LOCK_FLAGS =
  fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL | (fs.constants.O_NOFOLLOW ?? 0);

const MAX_OWNER_BYTES = 8 * 1024;

let sharedSleepCell: Int32Array | undefined;
try {
  sharedSleepCell = new Int32Array(new SharedArrayBuffer(4));
} catch {
  sharedSleepCell = undefined;
}

function sleepSync(ms: number): void {
  if (ms <= 0) return;
  if (sharedSleepCell) {
    try {
      Atomics.wait(sharedSleepCell, 0, 0, ms);
      return;
    } catch {
      // Fall through to brief spin if Atomics.wait is disallowed on this thread.
    }
  }
  const end = Date.now() + ms;
  while (Date.now() < end) {
    /* spin */
  }
}

async function sleepAsync(ms: number): Promise<void> {
  if (ms <= 0) return;
  await new Promise((resolve) => setTimeout(resolve, ms));
}

function isErrno(error: unknown, code: string): boolean {
  return (error as NodeJS.ErrnoException | null | undefined)?.code === code;
}

export function isProcessAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return isErrno(error, "EPERM");
  }
}

function readProcStartMarker(pid: number): string | undefined {
  try {
    // eslint-disable-next-line no-restricted-syntax -- /proc/<pid>/stat virtual file reports st.size === 0
    const raw = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
    // comm may contain spaces/parens — starttime is field 22, index 19 after ") ".
    const close = raw.lastIndexOf(") ");
    if (close < 0) return undefined;
    const trailing = raw.slice(close + 2).trim().split(/\s+/);
    const starttime = trailing[19];
    if (!starttime || !/^\d+$/.test(starttime)) return undefined;
    return starttime;
  } catch {
    return undefined;
  }
}

/**
 * Process-start marker: Linux `/proc/<pid>/stat` field 22 (starttime) when
 * `/proc` exists, else portable `ps -o lstart=` (macOS). Returns `undefined`
 * when unavailable — callers fall back to PID-only liveness.
 */
export function readProcessStartMarker(pid: number): string | undefined {
  if (!Number.isInteger(pid) || pid <= 0) return undefined;
  const fromProc = readProcStartMarker(pid);
  if (fromProc !== undefined) return fromProc;
  if (fs.existsSync("/proc/self/stat")) return undefined;
  return readPortableProcessStartMarker(pid);
}

export function ownerLooksLive(
  owner: { pid: number; processStartMarker?: string },
  checkAlive: (pid: number) => boolean = isProcessAlive,
  getStartMarker: (pid: number) => string | undefined = readProcessStartMarker,
): { live: boolean; reasonIfStale?: FileLockStaleReason } {
  if (!checkAlive(owner.pid)) {
    return { live: false, reasonIfStale: "stale_dead" };
  }
  if (typeof owner.processStartMarker === "string" && owner.processStartMarker.length > 0) {
    const liveMarker = getStartMarker(owner.pid);
    if (
      typeof liveMarker === "string" &&
      liveMarker.length > 0 &&
      liveMarker !== owner.processStartMarker
    ) {
      return { live: false, reasonIfStale: "stale_pid_reuse" };
    }
  }
  return { live: true };
}

export function parseFileLockOwner(raw: string): FileLockOwner | undefined {
  try {
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return undefined;
    const pid = parsed.pid;
    if (typeof pid !== "number" || !Number.isInteger(pid) || pid <= 0) return undefined;
    const nonce =
      typeof parsed.nonce === "string"
        ? parsed.nonce
        : typeof parsed.operationId === "string"
          ? parsed.operationId
          : "";
    const acquiredAt =
      typeof parsed.acquiredAt === "string"
        ? parsed.acquiredAt
        : typeof parsed.createdAt === "number" && Number.isFinite(parsed.createdAt)
          ? new Date(parsed.createdAt).toISOString()
          : "";
    const owner: FileLockOwner = { pid, nonce, acquiredAt };
    if (typeof parsed.processStartMarker === "string" && parsed.processStartMarker.length > 0) {
      owner.processStartMarker = parsed.processStartMarker;
    }
    return owner;
  } catch {
    return undefined;
  }
}

function buildOwnerRecord(
  now: () => Date,
  getStartMarker: (pid: number) => string | undefined,
): { owner: FileLockOwner; payload: string } {
  const marker = getStartMarker(process.pid);
  const owner: FileLockOwner = {
    pid: process.pid,
    nonce: randomBytes(12).toString("hex"),
    acquiredAt: now().toISOString(),
    ...(marker !== undefined ? { processStartMarker: marker } : {}),
  };
  return { owner, payload: `${JSON.stringify(owner)}\n` };
}

function readLockFileBoundedSync(lockPath: string): string | undefined {
  let fd: number | undefined;
  try {
    fd = fs.openSync(lockPath, READ_FLAGS);
    const st = fs.fstatSync(fd);
    if (!st.isFile() || st.size > MAX_OWNER_BYTES) return undefined;
    const buf = Buffer.alloc(st.size);
    let offset = 0;
    while (offset < buf.length) {
      const n = fs.readSync(fd, buf, offset, buf.length - offset, offset);
      if (n <= 0) break;
      offset += n;
    }
    return buf.subarray(0, offset).toString("utf8");
  } catch {
    return undefined;
  } finally {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        // ignore
      }
    }
  }
}

function evaluateFileLockStaleness(
  raw: string | undefined,
  mtimeMs: number,
  nowMs: number,
  staleMs: number,
  checkAlive: (pid: number) => boolean,
  getStartMarker: (pid: number) => string | undefined,
): { stale: boolean; owner?: FileLockOwner; reason?: FileLockStaleReason } {
  if (raw !== undefined) {
    const owner = parseFileLockOwner(raw);
    if (owner !== undefined) {
      const liveness = ownerLooksLive(owner, checkAlive, getStartMarker);
      if (!liveness.live) {
        return { stale: true, owner, reason: liveness.reasonIfStale };
      }
      return { stale: false, owner };
    }
  }
  const ageMs = Math.max(0, nowMs - mtimeMs);
  if (ageMs >= staleMs) {
    return {
      stale: true,
      reason: raw === undefined || raw.trim().length === 0 ? "stale_ownerless" : "stale_invalid_owner",
    };
  }
  return { stale: false };
}

function breakStaleFileLockSync(lockPath: string, inspectedRaw: string | undefined): boolean {
  const tombstone = `${lockPath}.stale-${process.pid}-${randomUUID()}`;
  try {
    fs.renameSync(lockPath, tombstone);
  } catch {
    return false;
  }
  let broken = false;
  try {
    const moved = readLockFileBoundedSync(tombstone);
    if (moved === inspectedRaw) {
      broken = true;
    } else {
      // A fresh holder replaced the lock between inspect and rename; restore it.
      try {
        fs.linkSync(tombstone, lockPath);
      } catch {
        // EEXIST: another newer lock already holds lockPath.
      }
    }
  } finally {
    try {
      fs.unlinkSync(tombstone);
    } catch {
      // Best-effort tombstone cleanup.
    }
  }
  return broken;
}

async function breakStaleFileLockAsync(
  lockPath: string,
  inspectedRaw: string | undefined,
): Promise<boolean> {
  const tombstone = `${lockPath}.stale-${process.pid}-${randomUUID()}`;
  try {
    await rename(lockPath, tombstone);
  } catch {
    return false;
  }
  let broken = false;
  try {
    let moved: string | undefined;
    try {
      moved = await readFile(tombstone, "utf8");
    } catch {
      moved = undefined;
    }
    if (moved === inspectedRaw) {
      broken = true;
    } else {
      await link(tombstone, lockPath).catch(() => {});
    }
  } finally {
    await unlink(tombstone).catch(() => {});
  }
  return broken;
}

/**
 * Inspect `lockPath` and atomically reclaim it if stale (dead PID, reused PID
 * via `processStartMarker` mismatch, or ownerless/corrupt lock past `staleMs`).
 * Returns `true` if a stale lock was reclaimed.
 */
export function tryReclaimStaleFileLockSync(
  lockPath: string,
  options: Pick<
    FileLockOptions,
    "staleMs" | "now" | "isProcessAlive" | "getProcessStartMarker" | "beforeBreak"
  > = {},
): boolean {
  const staleMs = Math.max(0, options.staleMs ?? DEFAULT_FILE_LOCK_STALE_MS);
  const now = options.now ?? (() => new Date());
  const checkAlive = options.isProcessAlive ?? isProcessAlive;
  const getStartMarker = options.getProcessStartMarker ?? readProcessStartMarker;

  let st: fs.Stats;
  try {
    st = fs.lstatSync(lockPath);
  } catch {
    return false;
  }
  if (!st.isFile()) return false;
  const raw = readLockFileBoundedSync(lockPath);
  const verdict = evaluateFileLockStaleness(
    raw,
    st.mtimeMs,
    now().getTime(),
    staleMs,
    checkAlive,
    getStartMarker,
  );
  if (!verdict.stale) return false;
  options.beforeBreak?.();
  return breakStaleFileLockSync(lockPath, raw);
}

function releaseFileLockSync(lockPath: string, expectedNonce: string): void {
  try {
    const raw = readLockFileBoundedSync(lockPath);
    if (raw === undefined) return;
    const owner = parseFileLockOwner(raw);
    if (owner?.nonce === expectedNonce) {
      fs.unlinkSync(lockPath);
    }
  } catch {
    // Already gone or not ours.
  }
}

async function releaseFileLockAsync(lockPath: string, expectedNonce: string): Promise<void> {
  try {
    const raw = await readFile(lockPath, "utf8");
    const owner = parseFileLockOwner(raw);
    if (owner?.nonce === expectedNonce) {
      await unlink(lockPath).catch(() => {});
    }
  } catch {
    // Already gone or not ours.
  }
}

/**
 * Synchronously acquire an exclusive owner-record lockfile at `lockPath`.
 * Throws `FileLockBusyError` on timeout — never runs unlocked.
 */
export function acquireFileLockSync(
  lockPath: string,
  options: FileLockOptions = {},
): HeldFileLock {
  const timeoutMs = Math.max(0, options.timeoutMs ?? DEFAULT_FILE_LOCK_TIMEOUT_MS);
  const staleMs = Math.max(0, options.staleMs ?? DEFAULT_FILE_LOCK_STALE_MS);
  const pollMs = Math.max(1, options.pollMs ?? DEFAULT_FILE_LOCK_POLL_MS);
  const ensureDir = options.ensureDir ?? true;
  const now = options.now ?? (() => new Date());
  const checkAlive = options.isProcessAlive ?? isProcessAlive;
  const getStartMarker = options.getProcessStartMarker ?? readProcessStartMarker;

  if (ensureDir) {
    fs.mkdirSync(path.dirname(lockPath), { recursive: true });
  }

  const { owner, payload } = buildOwnerRecord(now, getStartMarker);
  const deadline = Date.now() + timeoutMs;
  let observedOwner: FileLockOwner | undefined;

  for (let attempt = 0; ; attempt += 1) {
    try {
      options.checkTarget?.(lockPath);
      const fd = fs.openSync(lockPath, CREATE_LOCK_FLAGS, 0o600);
      try {
        fs.writeSync(fd, payload);
      } catch (writeErr) {
        try {
          fs.closeSync(fd);
        } catch {
          // ignore
        }
        try {
          fs.unlinkSync(lockPath);
        } catch {
          // ignore
        }
        throw writeErr;
      }
      fs.closeSync(fd);
      let released = false;
      return {
        lockPath,
        owner,
        release() {
          if (released) return;
          released = true;
          releaseFileLockSync(lockPath, owner.nonce);
        },
      };
    } catch (error) {
      if (!isErrno(error, "EEXIST")) {
        throw error;
      }
    }

    try {
      const st = fs.lstatSync(lockPath);
      if (!st.isFile()) {
        throw new FileLockBusyError(
          lockPath,
          undefined,
          `Lock path is not a regular file: ${lockPath}`,
        );
      }
      const raw = readLockFileBoundedSync(lockPath);
      const verdict = evaluateFileLockStaleness(
        raw,
        st.mtimeMs,
        now().getTime(),
        staleMs,
        checkAlive,
        getStartMarker,
      );
      if (verdict.owner) observedOwner = verdict.owner;
      if (verdict.stale) {
        options.beforeBreak?.();
        if (breakStaleFileLockSync(lockPath, raw)) {
          continue;
        }
      }
    } catch (error) {
      if (error instanceof FileLockBusyError) throw error;
      if (isErrno(error, "ENOENT")) continue;
      throw error;
    }

    const remaining = deadline - Date.now();
    if (remaining <= 0) {
      throw new FileLockBusyError(lockPath, observedOwner);
    }
    sleepSync(Math.min(pollMs, remaining));
  }
}

/**
 * Run `fn` synchronously under an exclusive owner-record lockfile.
 * Throws `FileLockBusyError` on timeout — never runs `fn` unlocked.
 */
export function withFileLockSync<T>(
  lockPath: string,
  fn: () => T,
  options: FileLockOptions = {},
): T {
  const held = acquireFileLockSync(lockPath, options);
  try {
    return fn();
  } finally {
    held.release();
  }
}

/**
 * Run `fn` asynchronously under an exclusive owner-record lockfile.
 * Throws `FileLockBusyError` on timeout — never runs `fn` unlocked.
 */
export async function withFileLock<T>(
  lockPath: string,
  fn: () => Promise<T>,
  options: FileLockOptions = {},
): Promise<T> {
  const timeoutMs = Math.max(0, options.timeoutMs ?? DEFAULT_FILE_LOCK_TIMEOUT_MS);
  const staleMs = Math.max(0, options.staleMs ?? DEFAULT_FILE_LOCK_STALE_MS);
  const pollMs = Math.max(1, options.pollMs ?? DEFAULT_FILE_LOCK_POLL_MS);
  const ensureDir = options.ensureDir ?? true;
  const now = options.now ?? (() => new Date());
  const checkAlive = options.isProcessAlive ?? isProcessAlive;
  const getStartMarker = options.getProcessStartMarker ?? readProcessStartMarker;

  if (ensureDir) {
    await mkdir(path.dirname(lockPath), { recursive: true });
  }

  const { owner, payload } = buildOwnerRecord(now, getStartMarker);
  const deadline = Date.now() + timeoutMs;
  let observedOwner: FileLockOwner | undefined;
  let acquired = false;

  try {
    while (true) {
      try {
        options.checkTarget?.(lockPath);
        const fh = await open(lockPath, "wx", 0o600);
        try {
          await fh.writeFile(payload, "utf8");
        } catch (writeErr) {
          await fh.close().catch(() => {});
          await unlink(lockPath).catch(() => {});
          throw writeErr;
        }
        await fh.close();
        acquired = true;
        break;
      } catch (error) {
        if (!isErrno(error, "EEXIST")) {
          throw error;
        }
      }

      try {
        const st = await lstat(lockPath);
        if (!st.isFile()) {
          throw new FileLockBusyError(
            lockPath,
            undefined,
            `Lock path is not a regular file: ${lockPath}`,
          );
        }
        let raw: string | undefined;
        try {
          raw = await readFile(lockPath, "utf8");
        } catch (readErr) {
          if (isErrno(readErr, "ENOENT")) continue;
          raw = undefined;
        }
        const verdict = evaluateFileLockStaleness(
          raw,
          st.mtimeMs,
          now().getTime(),
          staleMs,
          checkAlive,
          getStartMarker,
        );
        if (verdict.owner) observedOwner = verdict.owner;
        if (verdict.stale) {
          options.beforeBreak?.();
          if (await breakStaleFileLockAsync(lockPath, raw)) {
            continue;
          }
        }
      } catch (error) {
        if (error instanceof FileLockBusyError) throw error;
        if (isErrno(error, "ENOENT")) continue;
        throw error;
      }

      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        throw new FileLockBusyError(lockPath, observedOwner);
      }
      await sleepAsync(Math.min(pollMs, remaining));
    }

    return await fn();
  } finally {
    if (acquired) {
      await releaseFileLockAsync(lockPath, owner.nonce);
    }
  }
}

/**
 * Run `fn` asynchronously under an exclusive directory lock (`mkdir` +
 * `owner.json` inside), sharing the same owner-record, `processStartMarker`
 * PID-reuse check, atomic rename-to-tombstone stale breaking, and nonce-checked
 * release as `withFileLock`. Throws `FileLockBusyError` on timeout — never runs
 * `fn` unlocked.
 */
export async function withDirLock<T>(
  lockDir: string,
  fn: () => Promise<T>,
  options: FileLockOptions = {},
): Promise<T> {
  const timeoutMs = Math.max(0, options.timeoutMs ?? DEFAULT_FILE_LOCK_TIMEOUT_MS);
  const staleMs = Math.max(0, options.staleMs ?? DEFAULT_FILE_LOCK_STALE_MS);
  const pollMs = Math.max(1, options.pollMs ?? DEFAULT_FILE_LOCK_POLL_MS);
  const ensureDir = options.ensureDir ?? true;
  const now = options.now ?? (() => new Date());
  const checkAlive = options.isProcessAlive ?? isProcessAlive;
  const getStartMarker = options.getProcessStartMarker ?? readProcessStartMarker;

  if (ensureDir) {
    await mkdir(path.dirname(lockDir), { recursive: true, mode: 0o700 });
  }

  const ownerPath = path.join(lockDir, "owner.json");
  const { owner, payload } = buildOwnerRecord(now, getStartMarker);
  const deadline = Date.now() + timeoutMs;
  let observedOwner: FileLockOwner | undefined;
  let acquired = false;

  try {
    while (true) {
      try {
        options.checkTarget?.(lockDir);
        await mkdir(lockDir, { mode: 0o700 });
        try {
          await writeFile(ownerPath, payload, {
            encoding: "utf8",
            flag: "wx",
            mode: 0o600,
          });
        } catch (writeErr) {
          await rm(lockDir, { recursive: true, force: true }).catch(() => {});
          throw writeErr;
        }
        acquired = true;
        break;
      } catch (error) {
        if (!isErrno(error, "EEXIST")) {
          throw error;
        }
      }

      try {
        const st = await lstat(lockDir);
        if (!st.isDirectory()) {
          throw new FileLockBusyError(
            lockDir,
            undefined,
            `Lock path is not a directory: ${lockDir}`,
          );
        }
        let raw: string | undefined;
        try {
          raw = await readFile(ownerPath, "utf8");
        } catch {
          raw = undefined;
        }
        const verdict = evaluateFileLockStaleness(
          raw,
          st.mtimeMs,
          now().getTime(),
          staleMs,
          checkAlive,
          getStartMarker,
        );
        if (verdict.owner) observedOwner = verdict.owner;
        if (verdict.stale) {
          options.beforeBreak?.();
          const tombstone = `${lockDir}.stale-${process.pid}-${randomUUID()}`;
          let movedDir = false;
          try {
            await rename(lockDir, tombstone);
            movedDir = true;
          } catch {
            movedDir = false;
          }
          if (movedDir) {
            let movedRaw: string | undefined;
            try {
              movedRaw = await readFile(path.join(tombstone, "owner.json"), "utf8");
            } catch {
              movedRaw = undefined;
            }
            if (movedRaw !== raw) {
              // Fresh lock raced in; best-effort restore if slot is empty.
              try {
                await rename(tombstone, lockDir);
              } catch {
                await rm(tombstone, { recursive: true, force: true }).catch(() => {});
              }
            } else {
              await rm(tombstone, { recursive: true, force: true }).catch(() => {});
              continue;
            }
          }
        }
      } catch (error) {
        if (error instanceof FileLockBusyError) throw error;
        if (isErrno(error, "ENOENT")) continue;
        throw error;
      }

      const remaining = deadline - Date.now();
      if (remaining <= 0) {
        throw new FileLockBusyError(lockDir, observedOwner);
      }
      await sleepAsync(Math.min(pollMs, remaining));
    }

    return await fn();
  } finally {
    if (acquired) {
      try {
        const raw = await readFile(ownerPath, "utf8");
        const current = parseFileLockOwner(raw);
        if (current?.nonce === owner.nonce) {
          const releaseDir = `${lockDir}.rel-${process.pid}-${randomUUID()}`;
          try {
            await rename(lockDir, releaseDir);
            await rm(releaseDir, { recursive: true, force: true }).catch(() => {});
          } catch {
            await rm(lockDir, { recursive: true, force: true }).catch(() => {});
          }
        }
      } catch {
        // Already gone or replaced.
      }
    }
  }
}
