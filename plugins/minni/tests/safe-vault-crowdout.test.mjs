import assert from "node:assert/strict";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { recallMemory } from "../dist/daemon_transport.js";
import { searchSafeVaultNotes, searchVaultNotes } from "../dist/vault.js";

async function seedCrowdoutVault() {
  const root = await mkdtemp(path.join(os.tmpdir(), "minni-safe-crowdout-"));
  const conceptsDir = path.join(root, "wiki", "concepts");
  await mkdir(conceptsDir, { recursive: true });

  // 20 high-scoring private notes repeating the query terms heavily so they
  // strictly outscore every safe note under raw lexical ranking.
  for (let i = 1; i <= 20; i += 1) {
    const id = String(i).padStart(2, "0");
    await writeFile(
      path.join(conceptsDir, `private-decoy-${id}.md`),
      [
        "---",
        `title: Quantum Flux Capacitor Private Decoy ${id}`,
        "privacy: private",
        "status: accepted",
        "---",
        `# Quantum Flux Capacitor Private Decoy ${id}`,
        "",
        "quantum flux capacitor quantum flux capacitor quantum flux capacitor.",
        "quantum flux capacitor calibration notes for internal private review.",
      ].join("\n"),
      "utf8",
    );
  }

  // 3 lower-scoring safe notes matching the same query.
  for (let i = 1; i <= 3; i += 1) {
    await writeFile(
      path.join(conceptsDir, `safe-guide-${i}.md`),
      [
        "---",
        `title: Safe Guide ${i}`,
        "privacy: safe",
        "status: accepted",
        "---",
        `# Safe Guide ${i}`,
        "",
        `Operational summary mentioning quantum flux capacitor step ${i}.`,
      ].join("\n"),
      "utf8",
    );
  }

  return root;
}

test("searchSafeVaultNotes filters private notes before capping when 20 private notes outscore 3 safe notes", async () => {
  const vault = await seedCrowdoutVault();
  try {
    // Raw searchVaultNotes stays intact for scoring/candidate-parity tests:
    // top 3 raw hits are all private decoys (demonstrating the crowd-out).
    const rawTop3 = await searchVaultNotes(vault, "quantum flux capacitor", 3);
    assert.equal(rawTop3.length, 3);
    assert.ok(
      rawTop3.every((hit) => hit.privacy === "private"),
      `expected raw top 3 to be private decoys, got: ${rawTop3.map((h) => h.relativePath).join(", ")}`,
    );

    // searchSafeVaultNotes filters BEFORE capping: returns all 3 safe notes, 0 private.
    const safeTop3 = await searchSafeVaultNotes(vault, "quantum flux capacitor", 3);
    assert.equal(safeTop3.length, 3, `expected 3 safe notes, got ${safeTop3.length}`);
    assert.ok(
      safeTop3.every((hit) => hit.privacy === "safe" && hit.relativePath.includes("safe-guide-")),
      `unexpected hits: ${safeTop3.map((h) => `${h.relativePath}(${h.privacy})`).join(", ")}`,
    );
    assert.equal(
      safeTop3.filter((hit) => hit.privacy !== "safe").length,
      0,
      "private notes must never appear in searchSafeVaultNotes results",
    );
  } finally {
    await rm(vault, { recursive: true, force: true });
  }
});

test("offline recallMemory vault-fallback returns all 3 safe notes and 0 private notes despite 20 higher-scoring private notes", async () => {
  const vault = await seedCrowdoutVault();
  const missingSocket = path.join(vault, "nonexistent-minnid.sock");
  try {
    const res = await recallMemory({
      query: "quantum flux capacitor",
      limit: 3,
      vaultPath: vault,
      socketPath: missingSocket,
    });
    assert.equal(res.ok, true);
    assert.equal(res.source, "vault-fallback");
    const hits = Array.isArray(res.data?.results) ? res.data.results : [];
    assert.equal(hits.length, 3, `expected 3 safe fallback hits, got ${hits.length}`);
    for (const hit of hits) {
      assert.equal(hit.privacy, "safe", `leaked non-safe hit: ${JSON.stringify(hit)}`);
      assert.ok(
        String(hit.relativePath).includes("safe-guide-"),
        `expected safe-guide note, got ${hit.relativePath}`,
      );
    }
  } finally {
    await rm(vault, { recursive: true, force: true });
  }
});
