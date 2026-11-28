import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  FileLockBusyError,
  readProcessStartMarker,
  withDirLock,
  withFileLock,
  withFileLockSync,
} from "../dist/file-lock.js";
import { noteAfmGenerationSuccess, resetAfmGenerationProbeCache } from "../dist/afm.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..", "..");
const FILE_LOCK_JS = path.resolve(__dirname, "..", "dist", "file-lock.js");
const VENV_PYTHON = path.join(REPO_ROOT, ".venv", "bin", "python");

function spawnNodeLockHolder(lockPath) {
  const script = `
    const { withFileLock } = await import(${JSON.stringify(FILE_LOCK_JS)});
    await withFileLock(${JSON.stringify(lockPath)}, async () => {
      process.stdout.write("HELD\\n");
      setInterval(() => {}, 1000);
      await new Promise(() => {});
    }, { timeoutMs: 2000 });
  `;
  const child = spawn(process.execPath, ["--input-type=module", "-e", script], {
    stdio: ["ignore", "pipe", "pipe"],
  });
  const exited = new Promise((resolve) => child.once("exit", resolve));
  const held = new Promise((resolve, reject) => {
    let out = "";
    let err = "";
    child.stdout.on("data", (d) => {
      out += d;
      if (out.includes("HELD")) resolve();
    });
    child.stderr.on("data", (d) => {
      err += d;
    });
    child.once("exit", (code) => reject(new Error(`holder exited early (${code}): ${err}`)));
  });
  return { child, held, exited };
}

function spawnPythonLockHolder(lockPath) {
  const script = [
    "import sys, time",
    "from minni.file_lock import file_lock",
    `with file_lock(${JSON.stringify(lockPath)}, timeout_s=2.0):`,
    "    sys.stdout.write('HELD\\n')",
    "    sys.stdout.flush()",
    "    time.sleep(60)",
  ].join("\n");
  const child = spawn(VENV_PYTHON, ["-c", script], {
    stdio: ["ignore", "pipe", "pipe"],
    env: { ...process.env, PYTHONPATH: path.join(REPO_ROOT, "src") },
  });
  const exited = new Promise((resolve) => child.once("exit", resolve));
  const held = new Promise((resolve, reject) => {
    let out = "";
    let err = "";
    child.stdout.on("data", (d) => {
      out += d;
      if (out.includes("HELD")) resolve();
    });
    child.stderr.on("data", (d) => {
      err += d;
    });
    child.once("exit", (code) => reject(new Error(`python holder exited early (${code}): ${err}`)));
  });
  return { child, held, exited };
}

test("withFileLock and withFileLockSync fail closed on live holder and reclaim SIGKILLed holder", async (t) => {
  const dir = await mkdtemp(path.join(tmpdir(), "minni-flock-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const lockPath = path.join(dir, "resource.lock");
  const { child, held, exited } = spawnNodeLockHolder(lockPath);
  try {
    await held;
    const owner = JSON.parse(await readFile(lockPath, "utf8"));
    assert.equal(owner.pid, child.pid);
    assert.equal(typeof owner.nonce, "string");
    assert.ok(owner.nonce.length > 0);
    assert.ok(owner.acquiredAt);

    // Age lock well past staleMs — live owner must NOT be broken.
    const old = new Date(Date.now() - 60_000);
    await utimes(lockPath, old, old);

    let asyncRan = false;
    await assert.rejects(
      withFileLock(
        lockPath,
        async () => {
          asyncRan = true;
        },
        { timeoutMs: 120, staleMs: 500, pollMs: 10 },
      ),
      (err) => err instanceof FileLockBusyError && err.code === "FILE_LOCK_BUSY",
    );
    assert.equal(asyncRan, false, "withFileLock must never run unlocked on timeout");

    let syncRan = false;
    assert.throws(
      () =>
        withFileLockSync(
          lockPath,
          () => {
            syncRan = true;
          },
          { timeoutMs: 120, staleMs: 500, pollMs: 10 },
        ),
      (err) => err instanceof FileLockBusyError && err.code === "FILE_LOCK_BUSY",
    );
    assert.equal(syncRan, false, "withFileLockSync must never run unlocked on timeout");

    // SIGKILL holder -> next acquirer reclaims cleanly.
    child.kill("SIGKILL");
    await exited;

    let reclaimedAsync = false;
    await withFileLock(
      lockPath,
      async () => {
        reclaimedAsync = true;
      },
      { timeoutMs: 500, staleMs: 60_000 },
    );
    assert.equal(reclaimedAsync, true);
    assert.equal(existsSync(lockPath), false, "lock must be unlinked on release");
  } finally {
    child.kill("SIGKILL");
  }
});

test("processStartMarker mismatch breaks lock even when PID is alive (PID reuse)", async (t) => {
  const dir = await mkdtemp(path.join(tmpdir(), "minni-flock-reuse-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const lockPath = path.join(dir, "reuse.lock");

  const realMarker = readProcessStartMarker(process.pid);
  assert.ok(realMarker && realMarker.length > 0, "host must supply processStartMarker");

  await writeFile(
    lockPath,
    JSON.stringify({
      pid: process.pid,
      nonce: "prior-incarnation",
      acquiredAt: new Date().toISOString(),
      processStartMarker: "Thu Jan  1 00:00:00 1970",
    }),
    "utf8",
  );

  let ran = false;
  await withFileLock(
    lockPath,
    async () => {
      ran = true;
      const current = JSON.parse(await readFile(lockPath, "utf8"));
      assert.equal(current.processStartMarker, realMarker);
      assert.notEqual(current.nonce, "prior-incarnation");
    },
    { timeoutMs: 500, staleMs: 60_000 },
  );
  assert.equal(ran, true);
});

test("afm.ts persistProbeMutation skips write instead of clobbering unlocked when lock is held", async (t) => {
  const dir = await mkdtemp(path.join(tmpdir(), "minni-afm-lock-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const cacheFile = path.join(dir, "afm-probe-cache.json");
  const lockPath = `${cacheFile}.lock`;
  const prevEnv = process.env.MINNI_AFM_PROBE_CACHE;
  process.env.MINNI_AFM_PROBE_CACHE = cacheFile;
  resetAfmGenerationProbeCache();

  const sentinel = {
    version: 1,
    entries: {
      "bridge|http://127.0.0.1:11437/v1/chat/completions|sentinel": {
        reachable: true,
        generation_verified: true,
        detail: "sentinel",
        probed_at_ms: Date.now(),
      },
    },
  };
  await writeFile(cacheFile, JSON.stringify(sentinel), "utf8");

  const { child, held, exited } = spawnNodeLockHolder(lockPath);
  try {
    await held;
    // Must NOT throw (health path stays safe) AND must NOT clobber cacheFile unlocked!
    assert.doesNotThrow(() => {
      noteAfmGenerationSuccess("http://127.0.0.1:9999/v1/chat/completions", "bridge");
    });
    const onDisk = JSON.parse(await readFile(cacheFile, "utf8"));
    assert.deepEqual(
      Object.keys(onDisk.entries),
      ["bridge|http://127.0.0.1:11437/v1/chat/completions|sentinel"],
      "live lock holder must prevent concurrent unlocked clobber in afm.ts",
    );

    // After SIGKILL, afm.ts reclaims the dead lock and persists normally.
    child.kill("SIGKILL");
    await exited;
    noteAfmGenerationSuccess("http://127.0.0.1:9999/v1/chat/completions", "bridge");
    const afterKill = JSON.parse(await readFile(cacheFile, "utf8"));
    assert.ok(
      Object.keys(afterKill.entries).some((k) => k.includes("127.0.0.1:9999")),
      "dead holder lock must be reclaimed by afm.ts",
    );
    assert.equal(existsSync(lockPath), false);
  } finally {
    child.kill("SIGKILL");
    if (prevEnv === undefined) delete process.env.MINNI_AFM_PROBE_CACHE;
    else process.env.MINNI_AFM_PROBE_CACHE = prevEnv;
    resetAfmGenerationProbeCache();
  }
});

test("withDirLock fails closed on live holder and cleans up on release", async (t) => {
  const dir = await mkdtemp(path.join(tmpdir(), "minni-dlock-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const lockDir = path.join(dir, "cursors.lock");

  await withDirLock(
    lockDir,
    async () => {
      const owner = JSON.parse(await readFile(path.join(lockDir, "owner.json"), "utf8"));
      assert.equal(owner.pid, process.pid);
      await assert.rejects(
        withDirLock(lockDir, async () => {}, { timeoutMs: 80, pollMs: 10 }),
        (err) => err instanceof FileLockBusyError,
      );
    },
    { timeoutMs: 500 },
  );
  assert.equal(existsSync(lockDir), false);
});

test("cross-language interop: Python file_lock holder blocks TS withFileLockSync and SIGKILL is reclaimed", async (t) => {
  if (!existsSync(VENV_PYTHON)) {
    t.skip(`.venv python not found at ${VENV_PYTHON}`);
    return;
  }
  const dir = await mkdtemp(path.join(tmpdir(), "minni-interop-lock-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const lockPath = path.join(dir, "shared.lock");

  const { child, held, exited } = spawnPythonLockHolder(lockPath);
  try {
    await held;
    const owner = JSON.parse(await readFile(lockPath, "utf8"));
    assert.equal(owner.pid, child.pid);
    assert.equal(typeof owner.nonce, "string");
    assert.ok(owner.processStartMarker && owner.processStartMarker.length > 0);

    // TS must respect Python's live lock
    assert.throws(
      () => withFileLockSync(lockPath, () => {}, { timeoutMs: 120, pollMs: 10 }),
      (err) => err instanceof FileLockBusyError,
    );

    // SIGKILL Python -> TS reclaims cleanly
    child.kill("SIGKILL");
    await exited;

    let ran = false;
    withFileLockSync(
      lockPath,
      () => {
        ran = true;
      },
      { timeoutMs: 500 },
    );
    assert.equal(ran, true);
    assert.equal(existsSync(lockPath), false);
  } finally {
    child.kill("SIGKILL");
  }
});
