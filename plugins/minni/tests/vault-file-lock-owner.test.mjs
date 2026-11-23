// Regression: the cross-process vault file lock used to break ANY lock file
// whose mtime was >5s old (stat -> unlink, no owner check), so a live holder
// that ran past 5s got a second holder alongside it. The lock now carries an
// owner record (pid + nonce) and is only broken when that owner is dead.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, readFile, rm, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { vaultFileLockPath, withVaultFileLock } from "../dist/vault.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const VAULT_JS = path.resolve(__dirname, "..", "dist", "vault.js");

/** Spawn a real separate process that takes the lock and holds it until killed. */
function spawnHolder(targetFile) {
  const script = `
    const { withVaultFileLock } = await import(${JSON.stringify(VAULT_JS)});
    await withVaultFileLock(${JSON.stringify(targetFile)}, async () => {
      process.stdout.write("HELD\\n");
      setInterval(() => {}, 1000); // keep the event loop alive
      await new Promise(() => {}); // hold forever (until killed)
    });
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

test("a live holder past 5s keeps the lock; a dead holder's lock is broken", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "minni-vlock-owner-"));
  const target = path.join(dir, "audit.jsonl");
  const lockPath = vaultFileLockPath(target);
  const { child, held, exited } = spawnHolder(target);
  try {
    await held;
    const record = JSON.parse(await readFile(lockPath, "utf8"));
    assert.equal(record.pid, child.pid, "lock file must name its owner pid");
    assert.equal(typeof record.nonce, "string");
    // Age the lock well past the old 5s mtime threshold without waiting.
    const old = new Date(Date.now() - 60_000);
    await utimes(lockPath, old, old);

    let ranWhileHeld = false;
    await assert.rejects(
      withVaultFileLock(target, async () => {
        ranWhileHeld = true;
      }),
      /timed out acquiring vault file lock/,
    );
    assert.equal(ranWhileHeld, false, "second acquirer got in while the live owner held the lock");
    // The live owner's lock file must still be its own.
    assert.equal(JSON.parse(await readFile(lockPath, "utf8")).pid, child.pid);

    child.kill("SIGKILL");
    await exited;
    let ranAfterDeath = false;
    await withVaultFileLock(target, async () => {
      ranAfterDeath = true;
    });
    assert.equal(ranAfterDeath, true, "dead owner's lock must be broken");
  } finally {
    child.kill("SIGKILL");
    await rm(dir, { recursive: true, force: true });
    await rm(lockPath, { force: true });
  }
});

test("an aged lock file with no owner record (legacy build) is still broken", async () => {
  const dir = await mkdtemp(path.join(tmpdir(), "minni-vlock-legacy-"));
  const target = path.join(dir, "audit.jsonl");
  const lockPath = vaultFileLockPath(target);
  try {
    await writeFile(lockPath, "");
    const old = new Date(Date.now() - 60_000);
    await utimes(lockPath, old, old);
    let ran = false;
    await withVaultFileLock(target, async () => {
      ran = true;
    });
    assert.equal(ran, true);
  } finally {
    await rm(dir, { recursive: true, force: true });
    await rm(lockPath, { force: true });
  }
});
