# Contributing to Minni

Minni is pre-v1. The workflow below is what the repo actually enforces today
(hooks, CI, Makefile) — not aspirational process.

## Requirements

- Python 3.14, exactly the minor version pinned in `.python-version`. The engine
  venv is built for you by `make setup` using your system `python3` when it
  matches, or a uv-managed interpreter when it does not; you don't manage it by
  hand.
- Node >=20 (pinned in `.nvmrc`), for the TypeScript plugin under
  `plugins/minni/`.

## Setup

```bash
make setup
```

This builds `.venv` and installs engine dependencies, runs `npm ci` in
`plugins/minni/`, and sets `git config core.hooksPath .githooks` so the local
hooks are active for this clone. See `.githooks/README.md` for what the hooks
do and the `MINNI_SKIP_HOOKS` escape hatch.

## The commands you'll actually run

```bash
make check    # fast gate: lint + typecheck + public content scan + plugin build/test + scoped engine pytest (stamps .git/.proven-shas on a clean pass)
make attest   # full rootside attestation: make check + make smoke + check-versions --repo-only + check-public-boundary.sh
make promote  # verify HEAD's tree-SHA in .git/.proven-shas, push main to origin, and sync-root
make test     # full suites (engine pytest + plugin test, including e2e_real_minnid.test.mjs) — heavier, loads embedding/FAISS models
make smoke    # hermetic daemon smoke (scripts/repro-smoke.sh), isolated MINNI_HOME
```

Prefer the Make targets above: they set `PYTHONPATH=src` so a git worktree
does not silently import `minni` from another checkout's editable install
(#258). If you run bare pytest, use `PYTHONPATH=src .venv/bin/python -m pytest …`
from the repo root (scoped agent runs included).

The public content scan (`scripts/check-public-content.sh`: home paths, deep
vault paths, plan ids and credential shapes inside tracked files) runs over the
whole tree in CI and in `make check`. `.githooks/pre-push` runs it in range mode
(`--pre-push`), scanning only the lines the push adds, because CI runs after the
push. The receipt fast path keeps only the path check
(`scripts/check-public-boundary.sh`). It is defence in depth on top of the
local commit hook.

`make check` is the fast validation gate. It runs the gate body
(`make gate-fast`) through `scripts/promote-proven.sh --run-gate fast`, which
stamps `HEAD`'s tree-SHA into `.git/.proven-shas` with tier `fast` only when the
gate passed on a clean tree that did not change during the run (a one-off
`CHECK_PYTEST=...` override never stamps). There is no hand-stamping mode. The
`.githooks/pre-push` hook accepts only `fast`/`full` receipts (anything else is
reported as `receipt-untrusted`), runs `make check` on a miss, and refuses the
push if `make` is missing. `make attest` runs the same gate via
`scripts/promote-proven.sh --attest` and stamps it; `make promote` verifies the
receipt, pushes `main` to `origin`, and states the receipt's real scope in the
PR body. `make test` runs the full engine and plugin suites (including
the zero-mock Unix socket E2E gate `plugins/minni/tests/e2e_real_minnid.test.mjs`)
and is slower. `make smoke` runs the daemon in an isolated `MINNI_HOME` and
asserts no pollution of your real `~/.minni`.

See the Makefile (`make help`) for the full target list, including `lint`,
`typecheck`, `build`, `coverage`, `attest`, `promote`, and `daemon`.

## Dogfooding the live machine

If this checkout *is* the machine's live Minni install (editable pip +
wire-managed plugin tree under `~/.minni/plugin/`), do not refresh by hand
with a random mix of `git pull`, single-platform wire, and bulk propagate.

```bash
make sync-root              # fast-forward main, reinstall, rebuild, redeploy, verify
make sync-root DRY_RUN=1    # plan only
make check-versions         # read-only: pyproject / manifests / marketplace / install / deploy version agreement
make check-deployments      # --strict fleet surface check (also run by sync-root)
# process vs checkout tip (stale daemon / plugin_dist): minni status → deploy block
```

Fleet partition (D7): `minni wire all` covers codex / claude-code / kilocode /
grok. `propagate --platform all` covers **only** antigravity + cursor. After
wire adoption, **never bulk-propagate wire-primary platforms** and avoid
explicit `propagate update-plugin --platform codex|kilocode|grok` — those paths
still rewrite MCP onto legacy cache/agents trees. Prefer `minni wire …` or
`make sync-root`. Operator reference: [deploy/README.md](deploy/README.md).

## Pull requests

- **One concern per PR.** Keep the diff scoped to a single fix, feature, or
  refactor so it's reviewable.
- **No scratch or throwaway files in the diff.** The `pr-hygiene` CI workflow
  (`.github/workflows/pr-hygiene.yml`) rejects PRs that add:
  - PR-description scratch files (`pr_description.*`, `PR_DESCRIPTION.*`) —
    put that content in the actual GitHub PR body instead.
  - Generic scratch/temp/backup files (`*.scratch.*`, `*.tmp.*`, `*.bak`,
    trailing `~`).
  - OS junk (`.DS_Store`, `Thumbs.db`).
  - Any `.env*` file except `.env.example`, `.env.sample`, or `.env.template`
    — `.env` files hold secrets and must never be committed.
  - Top-level scratch notes (`notes.*`, `TODO.*`, `scratch.*`).

  If your branch trips this check, `git rm` the offending path, commit, and
  push again — the check reruns automatically.

## The memory firewall

Changes that touch memory storage, retrieval, scoring, or governance need a
maintainer discussion **before** you write code. Open an issue describing the
problem and proposed approach first. That surface spans both languages:

- **Engine (`src/minni/`)** — anything that affects how memories are written,
  ranked, retrieved, or authorized: `src/minni/db.py`, `src/minni/retrieval.py`
  (`src/minni/trie_index.py`, `src/minni/fts_search.py`,
  `src/minni/semantic_rerank.py`), `src/minni/writeback.py`,
  `src/minni/principal.py`, the AFM passes, the candidate/learning lifecycle.
- **Plugin security paths (`plugins/minni/src/`)** — the recall/privacy and
  model-facing-context gates enforced plugin-side: privacy gating and evidence
  fencing of vault content (e.g. the SEC-006/SEC-010 gates in `task.ts`),
  recall-guard and hook context injection, and AFM context preparation.
  Touching what reaches a model or bypasses a privacy gate is firewall
  territory even though it lives in TypeScript.

This surface is covered by `docs/archive/SECURITY_PLAN.md` and has correctness/security
properties that are easy to break silently; a PR that changes this behavior
without prior discussion is likely to be asked to start over as an issue.

Everything else — docs, plugin UI/tooling that doesn't gate model-facing
content, tests, packaging — doesn't need pre-approval; just open the PR.

## Commit style

This repo uses conventional-commit-style prefixes, observed in the git log:

```
feat(scope): ...
fix(scope): ...
chore: ...
test(scope): ...
docs: ...
security(scope): ...
```

The `(scope)` is optional but helpful when the change is localized (e.g.
`fix(engine): ...`, `feat(plugin): ...`). Write the subject line in the
imperative, present tense, and keep it short — put the "why" in the body if
it's not obvious.

## Code ownership

See `.github/CODEOWNERS`. Everything currently routes through @infektyd for
review.

### Test process budget

The full Node test and coverage commands run at most four test files at once.
Several files launch their own workers and perform durable filesystem writes;
unbounded file-level concurrency can exhaust a stress test's deadline through
competition with unrelated suites. The queue tests retain their 40-worker
bursts, completion deadlines, and persistence/order assertions. A passing bounded
suite does not establish queue latency under arbitrary machine load.
