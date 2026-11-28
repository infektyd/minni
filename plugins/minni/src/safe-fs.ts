import fs from "node:fs";

export const DEFAULT_MAX_REGULAR_FILE_BYTES = 4 * 1024 * 1024;

export const READ_REGULAR_FLAGS =
  fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW ?? 0) | (fs.constants.O_NONBLOCK ?? 0);

export type SafeReadResult =
  | { ok: true; text: string; size: number }
  | { ok: false; reason: "missing" | "not_regular" | "too_large" | "error"; code?: string };

export interface ReadRegularFileOptions {
  maxBytes?: number;
}

/**
 * Safely read a regular UTF-8 file without following symlinks (`O_NOFOLLOW`)
 * and without blocking on FIFOs (`O_NONBLOCK`), checking `fstatSync(fd)` on
 * the opened descriptor before allocating and reading up to `maxBytes`.
 */
export function readRegularFileSync(
  filePath: string,
  options?: ReadRegularFileOptions,
): SafeReadResult {
  const maxBytes = options?.maxBytes ?? DEFAULT_MAX_REGULAR_FILE_BYTES;
  let fd: number | undefined;
  try {
    fd = fs.openSync(filePath, READ_REGULAR_FLAGS);
    const stat = fs.fstatSync(fd);
    if (!stat.isFile()) {
      return { ok: false, reason: "not_regular" };
    }
    if (stat.size > maxBytes) {
      return { ok: false, reason: "too_large" };
    }
    const buffer = Buffer.alloc(stat.size);
    let filled = 0;
    while (filled < buffer.length) {
      const n = fs.readSync(fd, buffer, filled, buffer.length - filled, filled);
      if (n <= 0) break;
      filled += n;
    }
    return {
      ok: true,
      text: buffer.toString("utf8", 0, filled),
      size: filled,
    };
  } catch (error) {
    const rawCode = (error as { code?: unknown } | null)?.code;
    const code = typeof rawCode === "string" ? rawCode : undefined;
    if (code === "ENOENT") {
      return { ok: false, reason: "missing", code };
    }
    if (code === "ELOOP" || code === "EISDIR") {
      return { ok: false, reason: "not_regular", code };
    }
    return { ok: false, reason: "error", ...(code ? { code } : {}) };
  } finally {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        // Read-only descriptor close failure is non-fatal.
      }
    }
  }
}

/**
 * Convenience wrapper over `readRegularFileSync` returning the UTF-8 text on
 * success or `undefined` on missing/non-regular/oversized/error.
 */
export function readRegularFileTextSync(
  filePath: string,
  options?: ReadRegularFileOptions,
): string | undefined {
  const result = readRegularFileSync(filePath, options);
  return result.ok ? result.text : undefined;
}
