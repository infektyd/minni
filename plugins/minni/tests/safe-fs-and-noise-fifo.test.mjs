import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";

const DIST_DIR = path.resolve(import.meta.dirname, "..", "dist");
const { readRegularFileSync, readRegularFileTextSync } = await import(
  pathToFileURL(path.join(DIST_DIR, "safe-fs.js")).href
);

function withTempDir(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "minni-safe-fs-"));
  try {
    return fn(dir);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test("readRegularFileSync handles regular, missing, symlink, directory, oversized, and FIFO", () => {
  withTempDir((dir) => {
    const regularPath = path.join(dir, "regular.txt");
    fs.writeFileSync(regularPath, "hello-safe-fs", "utf8");
    const ok = readRegularFileSync(regularPath);
    assert.deepEqual(ok, { ok: true, text: "hello-safe-fs", size: 13 });
    assert.equal(readRegularFileTextSync(regularPath), "hello-safe-fs");

    const missingPath = path.join(dir, "does-not-exist.txt");
    const missing = readRegularFileSync(missingPath);
    assert.equal(missing.ok, false);
    assert.equal(missing.reason, "missing");
    assert.equal(missing.code, "ENOENT");
    assert.equal(readRegularFileTextSync(missingPath), undefined);

    const linkPath = path.join(dir, "link.txt");
    fs.symlinkSync(regularPath, linkPath);
    const linkRes = readRegularFileSync(linkPath);
    assert.equal(linkRes.ok, false);
    assert.equal(linkRes.reason, "not_regular");
    assert.equal(readRegularFileTextSync(linkPath), undefined);

    const subDir = path.join(dir, "subdir");
    fs.mkdirSync(subDir);
    const dirRes = readRegularFileSync(subDir);
    assert.equal(dirRes.ok, false);
    assert.equal(dirRes.reason, "not_regular");
    assert.equal(readRegularFileTextSync(subDir), undefined);

    const bigPath = path.join(dir, "big.txt");
    fs.writeFileSync(bigPath, "x".repeat(128), "utf8");
    const bigRes = readRegularFileSync(bigPath, { maxBytes: 64 });
    assert.equal(bigRes.ok, false);
    assert.equal(bigRes.reason, "too_large");
    assert.equal(readRegularFileTextSync(bigPath, { maxBytes: 64 }), undefined);

    if (process.platform !== "win32") {
      const fifoPath = path.join(dir, "pipe.fifo");
      execFileSync("mkfifo", [fifoPath]);
      const fifoRes = readRegularFileSync(fifoPath);
      assert.equal(fifoRes.ok, false);
      assert.equal(fifoRes.reason, "not_regular");
      assert.equal(readRegularFileTextSync(fifoPath), undefined);
    }
  });
});

test(
  "isRecallNoiseLastEnabled does not hang when <vault>/.runtime/flags.json is a FIFO",
  { skip: process.platform === "win32" },
  () => {
    withTempDir((vaultDir) => {
      const runtimeDir = path.join(vaultDir, ".runtime");
      fs.mkdirSync(runtimeDir, { recursive: true });
      const fifoPath = path.join(runtimeDir, "flags.json");
      execFileSync("mkfifo", [fifoPath]);

      const moduleUrl = pathToFileURL(path.join(DIST_DIR, "daemon_transport.js")).href;
      const script = [
        `import { isRecallNoiseLastEnabled } from ${JSON.stringify(moduleUrl)};`,
        `delete process.env.MINNI_RECALL_NOISE_LAST;`,
        `const result = isRecallNoiseLastEnabled(${JSON.stringify(vaultDir)});`,
        `process.stdout.write(JSON.stringify({ result }));`,
      ].join("\n");

      const child = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
        encoding: "utf8",
        timeout: 3000,
      });

      assert.equal(child.signal, null, `child timed out or was signalled: ${child.signal}`);
      assert.equal(child.status, 0, `child failed: stderr=${child.stderr}`);
      const parsed = JSON.parse(child.stdout);
      assert.equal(parsed.result, true);
    });
  },
);
