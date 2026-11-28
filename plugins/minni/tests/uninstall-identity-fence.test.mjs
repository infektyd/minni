import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import net from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

import {
  agentIdForVaultDirName,
  canonicalizePluginAgentId,
  isAgentUninstalled,
  readUninstalledAgentIds,
  recordActiveSessionWorkspace,
  resolveMcpSessionIdentity,
  uninstalledAgentDenialMessage,
} from "../dist/config.js";
import { executeLearnPipeline, harvestTranscriptDelta } from "../dist/jev-harvest.js";
import { harvestEvidence } from "../dist/team-harvest.js";

const PLUGIN_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SERVER_JS = path.join(PLUGIN_ROOT, "dist", "server.js");

async function writePrincipals(minniHome, { uninstalled = [], files = {} } = {}) {
  const principalsDir = path.join(minniHome, "principals");
  await mkdir(principalsDir, { recursive: true });
  await writeFile(
    path.join(principalsDir, ".uninstalled"),
    JSON.stringify({ uninstalled_agent_ids: uninstalled }, null, 2),
    "utf8",
  );
  for (const [fname, doc] of Object.entries(files)) {
    await writeFile(path.join(principalsDir, fname), JSON.stringify(doc, null, 2), "utf8");
  }
}

async function startFakeDaemon(socketPath) {
  const calls = [];
  const server = net.createServer((sock) => {
    let buf = "";
    sock.setEncoding("utf8");
    sock.on("data", (chunk) => {
      buf += chunk;
      let nl;
      while ((nl = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        const req = JSON.parse(line);
        calls.push(req);
        sock.write(`${JSON.stringify({ jsonrpc: "2.0", id: req.id, result: { ok: true, results: [] } })}\n`);
      }
    });
  });
  await new Promise((resolve) => server.listen(socketPath, resolve));
  return { server, calls, close: () => server.close() };
}

async function spawnMcpServer(t, { minniHome, home, socketPath, vaultPath, agentId }) {
  const proc = spawn(process.execPath, [SERVER_JS], {
    env: {
      ...process.env,
      HOME: home,
      MINNI_HOME: minniHome,
      MINNI_SOCKET_PATH: socketPath,
      MINNI_VAULT_PATH: vaultPath,
      MINNI_AGENT_ID: agentId,
      MINNI_HOOKS_ENABLED: "false",
    },
    stdio: ["pipe", "pipe", "pipe"],
  });
  t.after(() => proc.kill("SIGKILL"));

  const responses = new Map();
  const waiters = new Map();
  let buffered = "";
  proc.stdout.setEncoding("utf8");
  proc.stdout.on("data", (chunk) => {
    buffered += chunk;
    let nl;
    while ((nl = buffered.indexOf("\n")) >= 0) {
      const line = buffered.slice(0, nl).trim();
      buffered = buffered.slice(nl + 1);
      if (!line) continue;
      try {
        const msg = JSON.parse(line);
        if (msg.id !== undefined) {
          responses.set(msg.id, msg);
          waiters.get(msg.id)?.(msg);
        }
      } catch {
        // ignore protocol noise
      }
    }
  });

  let nextId = 1;
  const send = (msg) => proc.stdin.write(`${JSON.stringify(msg)}\n`);
  const request = (method, params) => {
    const id = nextId++;
    send({ jsonrpc: "2.0", id, method, params });
    return new Promise((resolve, reject) => {
      if (responses.has(id)) return resolve(responses.get(id));
      const timer = setTimeout(() => {
        waiters.delete(id);
        reject(new Error(`timeout waiting for MCP response id=${id} (${method})`));
      }, 15_000);
      waiters.set(id, (msg) => {
        clearTimeout(timer);
        waiters.delete(id);
        resolve(msg);
      });
    });
  };

  await request("initialize", {
    protocolVersion: "2024-11-05",
    capabilities: {},
    clientInfo: { name: "uninstall-identity-fence-test", version: "1.0.0" },
  });
  send({ jsonrpc: "2.0", method: "notifications/initialized" });

  return {
    callTool: async (name, args = {}) => {
      const resp = await request("tools/call", { name, arguments: args });
      return resp.result;
    },
  };
}

test("config helpers detect uninstalled agents across .uninstalled, local.json, and agent manifests", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "minni-uninstall-cfg-"));
  t.after(() => rm(root, { recursive: true, force: true }));

  await writePrincipals(root, {
    uninstalled: ["codex"],
    files: {
      "local.json": { uninstalled_agent_ids: ["gemini"] },
      "grok.json": { status: "uninstalled", agent_id: "grok" },
    },
  });

  const retired = readUninstalledAgentIds(root);
  assert.equal(retired.has("codex"), true);
  assert.equal(retired.has("gemini"), true);
  assert.equal(retired.has("grok"), true);
  assert.equal(isAgentUninstalled("codex", root), true);
  assert.equal(isAgentUninstalled("claude-code", root), false);
  assert.equal(canonicalizePluginAgentId("claudecode"), "claude-code");
  assert.equal(agentIdForVaultDirName("claudecode-vault"), "claude-code");
  assert.match(
    uninstalledAgentDenialMessage("codex"),
    /agent 'codex' is uninstalled; reinstall via 'minni wire codex'/,
  );
  assert.match(
    uninstalledAgentDenialMessage("claude-code"),
    /reinstall via 'minni wire claudecode'/,
  );
});

test("resolveActiveVaultPath never selects an uninstalled default vault", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "minni-uninstall-vault-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  await mkdir(path.join(root, "claudecode-vault"), { recursive: true });
  await mkdir(path.join(root, "codex-vault"), { recursive: true });
  await writePrincipals(root, { uninstalled: ["claudecode"] });

  const configUrl = pathToFileURL(path.join(PLUGIN_ROOT, "dist", "config.js")).href;
  const cleanEnv = { ...process.env, HOME: root, MINNI_HOME: root };
  delete cleanEnv.MINNI_VAULT_PATH;
  delete cleanEnv.MINNI_AGENT_ID;

  const { stdout } = await execFileAsync(
    process.execPath,
    [
      "--input-type=module",
      "-e",
      `import { resolveActiveVaultPath } from ${JSON.stringify(configUrl)};
       console.log(JSON.stringify({
         defaulted: resolveActiveVaultPath(),
         fromUnknown: resolveActiveVaultPath(${JSON.stringify(path.join(root, "unknown-vault"))}),
       }));`,
    ],
    { env: cleanEnv },
  );
  const { defaulted, fromUnknown } = JSON.parse(stdout.trim());
  for (const picked of [defaulted, fromUnknown]) {
    assert.notEqual(
      path.resolve(picked),
      path.resolve(path.join(root, "claudecode-vault")),
      "uninstalled claudecode-vault must not be adopted automatically",
    );
    assert.equal(
      path.resolve(picked),
      path.resolve(path.join(root, "codex-vault")),
      "remaining active sibling vault should be preferred over uninstalled vault",
    );
  }
});

test("resolveMcpSessionIdentity refuses uninstalled session hints instead of adopting them", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "minni-uninstall-hint-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const vault = path.join(root, "shared-vault");
  await mkdir(vault, { recursive: true });
  await writePrincipals(root, { uninstalled: ["grok"] });

  // Plant a live-PID active-session hint owned by an uninstalled agent ("grok").
  recordActiveSessionWorkspace(vault, "/tmp/ws-grok", {
    agentId: "grok",
    hostPid: process.pid,
    sessionId: "grok-retired-session",
  });

  const prevMinniHome = process.env.MINNI_HOME;
  process.env.MINNI_HOME = root;
  try {
    const identity = resolveMcpSessionIdentity(vault, {
      agentId: "grok",
      hostPid: process.pid,
      checkHostPidAlive: false,
    });
    assert.notEqual(identity.sessionId, "grok-retired-session");
  } finally {
    if (prevMinniHome === undefined) delete process.env.MINNI_HOME;
    else process.env.MINNI_HOME = prevMinniHome;
  }
});

test("team-harvest and jev-harvest skip or refuse uninstalled agents without dispatching", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "minni-uninstall-harvest-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const vault = path.join(root, "codex-vault");
  await mkdir(vault, { recursive: true });
  await writePrincipals(root, { uninstalled: ["codex"] });

  const prevMinniHome = process.env.MINNI_HOME;
  process.env.MINNI_HOME = root;
  try {
    let afmCalled = false;
    let inboxWritten = false;
    const teamResults = await harvestEvidence(
      {
        task: "Harvest test",
        vaultPath: vault,
        runtimeId: "team-uninstall",
        reports: [
          {
            agentId: "codex",
            status: "completed",
            summary: "Fixed thing",
            evidence: ["ran check"],
          },
        ],
      },
      {
        callAfm: async () => {
          afmCalled = true;
          return "LEARNING: should not run";
        },
        writeInbox: async () => {
          inboxWritten = true;
          throw new Error("should not write inbox");
        },
        audit: async () => {},
      },
    );
    assert.equal(afmCalled, false);
    assert.equal(inboxWritten, false);
    assert.equal(teamResults.length, 1);
    assert.equal(teamResults[0].source, "skipped");
    assert.match(teamResults[0].reason ?? "", /uninstalled/i);

    const transcriptPath = path.join(root, "codex-session.jsonl");
    await writeFile(
      transcriptPath,
      JSON.stringify({
        type: "user",
        origin: { kind: "human" },
        message: { role: "user", content: "Never bypass test gates." },
      }) + "\n",
      "utf8",
    );
    let extractorCalled = false;
    const deltaResult = await harvestTranscriptDelta(
      {
        vaultPath: vault,
        agentId: "codex",
        extractor: async () => {
          extractorCalled = true;
          return undefined;
        },
      },
      { sessionId: "sess-uninstalled-codex", transcriptPath },
    );
    assert.equal(extractorCalled, false);
    assert.equal(deltaResult.harvested, false);
    assert.equal(deltaResult.reason, "agent-uninstalled");

    const jevResult = await executeLearnPipeline({
      vaultPath: vault,
      agentId: "codex",
      sessionId: "sess-uninstalled-codex",
      payload: {
        title: "Avoid bypassing gates",
        content: "Always run the authoritative gate before declaring a fix done.",
        category: "workflow",
        source: "jev_harvest",
      },
    });
    assert.equal(jevResult.ok, false);
    assert.equal(jevResult.status, "agent-uninstalled");
    assert.match(jevResult.error ?? "", /reinstall via 'minni wire codex'/);
  } finally {
    if (prevMinniHome === undefined) delete process.env.MINNI_HOME;
    else process.env.MINNI_HOME = prevMinniHome;
  }
});

test("live dist/server.js refuses uninstalled agent MCP tool calls without forwarding to daemon", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "minni-uninstall-srv-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const home = path.join(root, "home");
  const minniHome = path.join(home, ".minni");
  const vault = path.join(minniHome, "codex-vault");
  await mkdir(vault, { recursive: true });
  await writePrincipals(minniHome, { uninstalled: ["codex"] });

  const socketPath = path.join(root, "minnid.sock");
  const daemon = await startFakeDaemon(socketPath);
  t.after(() => daemon.close());

  const server = await spawnMcpServer(t, {
    minniHome,
    home,
    socketPath,
    vaultPath: vault,
    agentId: "codex",
  });

  const recallRes = await server.callTool("minni_recall", { query: "test architecture" });
  const recallText = recallRes?.content?.[0]?.text ?? "";
  const recallPayload = JSON.parse(recallText);
  assert.equal(recallPayload.status, "gate-rejected");
  assert.equal(recallPayload.reason, "agent_uninstalled");
  assert.match(recallPayload.error, /reinstall via 'minni wire codex'/);

  const statusRes = await server.callTool("minni_status", {});
  const statusPayload = JSON.parse(statusRes?.content?.[0]?.text ?? "{}");
  assert.equal(statusPayload.status, "gate-rejected");
  assert.equal(statusPayload.reason, "agent_uninstalled");

  assert.equal(
    daemon.calls.length,
    0,
    "uninstalled server.js must fail closed locally before hitting daemon socket",
  );
});
