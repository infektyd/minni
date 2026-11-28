import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { redactPaths, redactSecrets, redactText, redactValue } from "../dist/redaction.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const CORPUS_PATH = path.resolve(__dirname, "../../../tests/fixtures/redaction_corpus.json");

function expand(text) {
  const armour = "-".repeat(5);
  const privKind = "RSA " + "PRIVATE" + " KEY";
  const tokens = {
    "{{SK_KEY}}": "sk-" + "TESTEXAMPLETOKEN0123456789",
    "{{GHP_TOKEN}}": "ghp_" + "TESTTESTTESTTESTTESTTESTTES",
    "{{GH_PAT}}": "github" + "_pat_" + "TESTTEST0TESTTESTTESTTESTTEST",
    "{{AWS_KEY}}": "AKIA" + "TESTTESTTESTTEST",
    "{{AWS_ASIA}}": "ASIA" + "TESTTESTTESTTEST",
    "{{SLACK_TOKEN}}": "xox" + "b-" + "0000000000-FAKEFAKEFAKE",
    "{{GOOGLE_KEY}}": "AIza" + "SyTESTEXAMPLEKEY0123456789",
    "{{PEM_BEGIN}}": `${armour}BEGIN ${privKind}${armour}`,
    "{{PEM_END}}": `${armour}END ${privKind}${armour}`,
  };
  let out = text;
  for (const [placeholder, value] of Object.entries(tokens)) {
    out = out.replaceAll(placeholder, value);
  }
  return out;
}

test("redaction corpus parity (TypeScript surface)", async () => {
  const corpus = JSON.parse(await readFile(CORPUS_PATH, "utf8"));
  assert.ok(Array.isArray(corpus.cases) && corpus.cases.length > 0);
  for (const c of corpus.cases) {
    const inp = expand(c.input);
    const { text: out, changed } = redactText(inp);
    assert.equal(changed, c.expect_changed, `${c.id}: changed=${changed}, out=${JSON.stringify(out)}`);
    for (const needle of c.must_contain) {
      const exp = expand(needle);
      assert.ok(out.includes(exp), `${c.id}: expected ${JSON.stringify(exp)} in ${JSON.stringify(out)}`);
    }
    for (const forbidden of c.must_not_contain) {
      const forb = expand(forbidden);
      assert.ok(!out.includes(forb), `${c.id}: forbidden ${JSON.stringify(forb)} leaked in ${JSON.stringify(out)}`);
    }
  }
});

test("redactPaths, redactSecrets, and redactValue custom placeholders", () => {
  const p = redactPaths("see /Users/someuser/a.txt and model.fmadapter", {
    pathPlaceholder: "[local-path]",
    adapterPlaceholder: "[adapter-file]",
  });
  assert.equal(p.changed, true);
  assert.ok(p.text.includes("[local-path]"));
  assert.ok(p.text.includes("[adapter-file]"));
  assert.ok(!p.text.includes("/Users/someuser"));
  assert.ok(!p.text.includes("model.fmadapter"));

  const s = redactSecrets("password=topsecret99 /Users/someuser/a.txt");
  assert.equal(s.changed, true);
  assert.ok(s.text.includes("password=[REDACTED]"));
  assert.ok(s.text.includes("/Users/someuser/a.txt"));

  const v = redactValue(
    { a: ["password=topsecret99", "/home/someuser/x.log"], n: 42 },
    { pathPlaceholder: "[local-path]" },
  );
  assert.equal(v.changed, true);
  assert.deepEqual(v.value, { a: ["password=[REDACTED]", "[local-path]"], n: 42 });
});
