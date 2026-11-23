// SEC-006 regression: recallMemory's offline vault fallback (daemon down,
// socket missing, or JSON-RPC timeout) must apply the same privacy gate as the
// daemon path. Before the fix it returned raw searchVaultNotes hits, so
// `privacy: private` / `local-only` note bodies reached model-facing text.
import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import { recallMemory, recallResponseText } from "../dist/daemon_transport.js";

const PRIVATE_BODY = "zebracrossing private body ALPHA-PRIV-7731";
const LOCAL_BODY = "zebracrossing local-only body BRAVO-LOCAL-4410";
const SAFE_BODY = "zebracrossing shared safe body CHARLIE-SAFE-9902";

async function makeVault({ withSafe }) {
  const vault = await mkdtemp(path.join(tmpdir(), "minni-recall-fallback-privacy-"));
  const dir = path.join(vault, "wiki", "concepts");
  await mkdir(dir, { recursive: true });
  // Enough private notes to fill the whole limit window, so a cap-before-filter
  // implementation would starve the safe note out entirely.
  for (let i = 0; i < 6; i += 1) {
    await writeFile(
      path.join(dir, `zebra-private-${i}.md`),
      `---\ntitle: zebracrossing private ${i}\nprivacy: private\nstatus: accepted\n---\n\n# zebracrossing private ${i}\n\n${PRIVATE_BODY} zebracrossing zebracrossing\n`,
    );
  }
  await writeFile(
    path.join(dir, "zebra-local.md"),
    `---\ntitle: zebracrossing local\nprivacy: local-only\nstatus: accepted\n---\n\n# zebracrossing local\n\n${LOCAL_BODY} zebracrossing zebracrossing\n`,
  );
  if (withSafe) {
    await writeFile(
      path.join(dir, "zebra-safe.md"),
      `---\ntitle: zebracrossing safe\nprivacy: safe\nstatus: accepted\n---\n\n# zebracrossing safe\n\n${SAFE_BODY}\n`,
    );
  }
  return vault;
}

for (const error of [
  "Socket not found: /nonexistent/minnid.sock",
  "connect ECONNREFUSED /tmp/minnid.sock",
  "JSON-RPC request timed out",
]) {
  test(`recall vault-fallback drops private/local-only notes (${error})`, async () => {
    const vault = await makeVault({ withSafe: false });
    try {
      const res = await recallMemory(
        { query: "zebracrossing", limit: 3, vaultPath: vault },
        async () => ({ ok: false, error }),
      );
      assert.equal(res.ok, true);
      assert.equal(res.source, "vault-fallback");
      const serialized = JSON.stringify(res.data);
      assert.ok(!serialized.includes("ALPHA-PRIV-7731"), `private body leaked: ${serialized.slice(0, 400)}`);
      assert.ok(!serialized.includes("BRAVO-LOCAL-4410"), `local-only body leaked: ${serialized.slice(0, 400)}`);
      assert.equal(res.data.results.length, 0);
      const text = recallResponseText("zebracrossing", res, []);
      assert.ok(!text.includes("ALPHA-PRIV-7731"));
      assert.ok(!text.includes("BRAVO-LOCAL-4410"));
    } finally {
      await rm(vault, { recursive: true, force: true });
    }
  });
}

test("recall vault-fallback filters before capping so a safe note still surfaces", async () => {
  const vault = await makeVault({ withSafe: true });
  try {
    const res = await recallMemory(
      // 7 non-safe notes outrank the 1 safe note; limit 3 means a
      // cap-then-filter implementation sees only non-safe hits and returns 0.
      { query: "zebracrossing", limit: 3, vaultPath: vault },
      async () => ({ ok: false, error: "Socket not found: /nonexistent/minnid.sock" }),
    );
    assert.equal(res.source, "vault-fallback");
    const serialized = JSON.stringify(res.data);
    assert.ok(!serialized.includes("ALPHA-PRIV-7731"));
    assert.ok(!serialized.includes("BRAVO-LOCAL-4410"));
    assert.ok(serialized.includes("zebra-safe"), `safe note missing: ${serialized.slice(0, 400)}`);
    assert.ok(res.data.results.length <= 3);
  } finally {
    await rm(vault, { recursive: true, force: true });
  }
});
