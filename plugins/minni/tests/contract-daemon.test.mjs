import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, realpathSync } from "node:fs";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  drillMemory,
  jsonRpcSocketRequest,
  learnMemory,
  recallMemory,
} from "../dist/daemon_transport.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..", "..");
const VENV_PYTHON = path.join(REPO_ROOT, ".venv", "bin", "python");

async function waitForDaemonReady(socketPath, child, stderrRef, timeoutMs = 15_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`minnid exited early with code ${child.exitCode}: ${stderrRef.text}`);
    }
    if (existsSync(socketPath)) {
      const res = await jsonRpcSocketRequest(
        socketPath,
        "status",
        { agent_id: "claude-code" },
        { timeoutMs: 2_000 },
      );
      if (res.ok) {
        return res;
      }
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`Timed out waiting for minnid socket ${socketPath}: ${stderrRef.text}`);
}

async function stopChild(child) {
  if (!child || child.exitCode !== null) return;
  child.kill("SIGTERM");
  const exited = await Promise.race([
    new Promise((resolve) => child.once("exit", () => resolve(true))),
    new Promise((resolve) => setTimeout(() => resolve(false), 2_000)),
  ]);
  if (!exited && child.exitCode === null) {
    child.kill("SIGKILL");
    await new Promise((resolve) => child.once("exit", resolve));
  }
}

test("contract-daemon: real offline minnid JSON-RPC round-trip over Unix socket", async (t) => {
  if (!existsSync(VENV_PYTHON)) {
    t.skip(`.venv python not found at ${VENV_PYTHON}`);
    return;
  }

  // Keep socket path short (<104 bytes macOS AF_UNIX limit).
  const root = await mkdtemp("/tmp/minni-ct-");
  const realRoot = realpathSync(root);
  const isoHome = path.join(realRoot, "h");
  const isoMinni = path.join(realRoot, "m");
  const isoVault = path.join(isoMinni, "claudecode-vault");
  const isoPrincipals = path.join(isoMinni, "principals");
  const sockPath = path.join(root, "d.sock");
  await mkdir(isoHome, { recursive: true });
  await mkdir(isoVault, { recursive: true });
  await mkdir(isoPrincipals, { recursive: true, mode: 0o700 });
  await writeFile(
    path.join(isoPrincipals, "claude-code.json"),
    JSON.stringify({
      agent_id: "claude-code",
      workspace_id: "ws-contract",
      capabilities: [
        "search",
        "read",
        "learn",
        "feedback",
        "log_event",
        "handoff",
        "export",
        "govern",
      ],
      allowed_vault_roots: [
        isoVault,
        path.join(isoMinni, "vault"),
        path.join(isoMinni, "shared"),
      ],
    }),
    { encoding: "utf8", mode: 0o600 },
  );

  const realHome = (() => {
    try {
      return os.userInfo().homedir || os.homedir();
    } catch {
      return os.homedir();
    }
  })();
  const childEnv = { ...process.env };
  delete childEnv.MINNI_VAULT;
  delete childEnv.MINNI_AGENT_ID;
  delete childEnv.MINNI_WORKSPACE_ID;
  const stderrRef = { text: "" };
  const child = spawn(
    VENV_PYTHON,
    ["-u", "-m", "minni.minnid", "--socket", sockPath],
    {
      cwd: REPO_ROOT,
      stdio: ["ignore", "pipe", "pipe"],
      env: {
        ...childEnv,
        HOME: isoHome,
        MINNI_HOME: isoMinni,
        MINNI_VAULT_PATH: isoVault,
        MINNI_SOCKET: sockPath,
        HF_HOME: process.env.HF_HOME || path.join(realHome, ".cache", "huggingface"),
        HF_HUB_OFFLINE: "1",
        TRANSFORMERS_OFFLINE: "1",
        MINNI_BACKFILL: "off",
        MINNI_AFM_PROVIDER_MODE: "disabled",
        PYTHONPATH: path.join(REPO_ROOT, "src"),
      },
    },
  );
  child.stderr.on("data", (chunk) => {
    stderrRef.text += chunk.toString("utf8");
  });

  t.after(async () => {
    await stopChild(child);
    await rm(root, { recursive: true, force: true });
  });

  // Seed a real vault note so vault_index_doc + recallMemory + drillMemory exercise full round-trip.
  const decisionsDir = path.join(isoVault, "wiki", "decisions");
  await mkdir(decisionsDir, { recursive: true });
  const sentinelToken = "zirconium-4271";
  const noteRelPath = `wiki/decisions/${sentinelToken}.md`;
  const notePath = path.join(isoVault, noteRelPath);
  const noteContent = [
    "---",
    `title: ${sentinelToken} calibration factor`,
    "layer: knowledge",
    "privacy: safe",
    "status: accepted",
    "---",
    "",
    `Contract test sentinel: ${sentinelToken} calibration factor is 9.81.`,
    "",
  ].join("\n");
  await writeFile(notePath, noteContent, "utf8");

  // 1. status
  const statusRes = await waitForDaemonReady(sockPath, child, stderrRef);
  assert.equal(statusRes.ok, true, `status failed: ${statusRes.error}`);
  assert.ok(statusRes.data && typeof statusRes.data === "object");
  assert.ok("daemon" in statusRes.data, "status must include daemon block");
  assert.ok("engine" in statusRes.data, "status must include engine block");

  // Index the seeded vault note over JSON-RPC.
  const indexRes = await jsonRpcSocketRequest(
    sockPath,
    "vault_index_doc",
    {
      content: noteContent,
      path: noteRelPath,
      agent: "claude-code",
      agent_id: "claude-code",
      privacy_level: "safe",
      page_status: "accepted",
      layer: "knowledge",
      workspace_id: "ws-contract",
    },
    { timeoutMs: 10_000 },
  );
  assert.equal(indexRes.ok, true, `vault_index_doc failed: ${indexRes.error}`);

  // 2. learn (stages a candidate in governance mode or commits directly)
  const learnRes = await learnMemory({
    content: `Contract test learning: ${sentinelToken} calibration factor is 9.81.`,
    category: "decision",
    agentId: "claude-code",
    workspaceId: "ws-contract",
    socketPath: sockPath,
  });
  assert.equal(learnRes.ok, true, `learn failed: ${learnRes.error}`);
  assert.ok(learnRes.data && typeof learnRes.data === "object");
  assert.ok(
    learnRes.data.status === "proposed" || learnRes.data.status === "ok",
    `unexpected learn status: ${JSON.stringify(learnRes.data)}`,
  );

  // 3. listCandidates
  const listRes = await jsonRpcSocketRequest(
    sockPath,
    "list_candidates",
    { status: "proposed", agent_id: "claude-code" },
    { timeoutMs: 5_000 },
  );
  assert.equal(listRes.ok, true, `list_candidates failed: ${listRes.error}`);
  assert.ok(listRes.data && typeof listRes.data === "object");
  const candidates = Array.isArray(listRes.data.candidates) ? listRes.data.candidates : [];
  assert.ok(candidates.length >= 1, `expected staged candidate, got: ${JSON.stringify(listRes.data)}`);

  // 4. resolveCandidate (accept staged candidate into durable memory)
  const candidateId = candidates[0].candidate_id ?? candidates[0].id;
  assert.equal(typeof candidateId, "number", `candidate row missing id: ${JSON.stringify(candidates[0])}`);
  const resolveRes = await jsonRpcSocketRequest(
    sockPath,
    "resolve_candidate",
    {
      candidate_id: candidateId,
      decision: "accept",
      reason: "contract-daemon test accept",
      agent_id: "claude-code",
    },
    { timeoutMs: 5_000 },
  );
  assert.equal(resolveRes.ok, true, `resolve_candidate failed: ${resolveRes.error}`);

  // 5. recallMemory -> verify <EVIDENCE> round-trip
  const recallRes = await recallMemory({
    query: `${sentinelToken} calibration factor`,
    agentId: "claude-code",
    vaultPath: isoVault,
    workspaceId: "ws-contract",
    limit: 5,
    socketPath: sockPath,
    timeoutMs: 10_000,
  });
  assert.equal(recallRes.ok, true, `recallMemory failed: ${recallRes.error}`);
  assert.ok(recallRes.data && Array.isArray(recallRes.data.results), "recall must return results array");
  const matched = recallRes.data.results.find(
    (item) => typeof item?.text === "string" && item.text.includes(sentinelToken),
  );
  assert.ok(
    matched,
    `expected recall hit containing ${sentinelToken}, got: ${JSON.stringify(recallRes.data.results)}`,
  );
  assert.ok(
    matched.text.includes("<EVIDENCE"),
    `recall hit must carry <EVIDENCE> framing, got: ${matched.text}`,
  );

  // 6. drillMemory on the returned hit reference
  const drillRef =
    (typeof matched.wikilink === "string" && matched.wikilink) ||
    (typeof matched.source === "string" && matched.source) ||
    (typeof matched.doc_id === "number" ? String(matched.doc_id) : undefined);
  assert.ok(drillRef, `matched hit should expose a drillable reference: ${JSON.stringify(matched)}`);
  const drillRes = await drillMemory(
    { daemonSocketPath: sockPath, agentId: "claude-code", vaultPath: isoVault },
    {
      references: [drillRef],
      ...(typeof matched.doc_id === "number" ? { resultIds: [matched.doc_id] } : {}),
      depth: "document",
    },
  );
  assert.equal(drillRes.ok, true, `drillMemory failed: ${drillRes.error}`);
  assert.ok(drillRes.data && typeof drillRes.data === "object");
});
