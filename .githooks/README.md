# Git hooks

Committed hooks that enforce the same gates locally that CI runs. They live in
this directory (`core.hooksPath`) rather than `.git/hooks/` so they are version
controlled and shared.

## Enable

Once per clone:

```bash
git config core.hooksPath .githooks
```

This is opt-in by design — it is not set automatically, and it does not touch
your global git config beyond this repository.

## What runs

| Hook | When | What it does |
|---|---|---|
| `pre-commit` | every commit | 1) public-boundary guard (blocks staged paths matching `.gitignore`/`.gitfilters`); 2) fast lint gate: `.venv` `ruff` (only if `src/minni/**/*.py` or `tests/**/*.py` staged) + `eslint` + `tsc --noEmit` (only if `plugins/minni/{src,tests}` staged). No full test run, so commits stay fast. |
| `commit-msg` | every commit | Automatically strips harness-injected session-URL trailers from commit messages and blocks any remaining session URLs or local operator home paths in commit prose. |
| `pre-push` | every push | Runs `check-public-boundary.sh`, `check-migrations.sh`, and `check-public-content.sh --pre-push` (added diff lines and commit messages in the pushed range). Then checks `.git/.proven-shas` for `HEAD`'s tree-SHA receipt (stamped only by a passing `make check` / `make attest` gate run via `scripts/promote-proven.sh`; receipts without tier `fast`/`full` are rejected as `receipt-untrusted`); on a cache miss, runs `make check`, and refuses the push if `make` is missing — ruff + plugin eslint/typecheck/build/test + scoped engine pytest. The full gate before code leaves your machine. |

## Escape hatch

Skip the hooks for a single git command (e.g. a WIP commit) without disabling
them:

```bash
MINNI_SKIP_HOOKS=1 git commit -m "wip"
MINNI_SKIP_HOOKS=1 git push
```

The hooks degrade gracefully: if `.venv`, `plugins/minni/node_modules`,
or `make` are missing, the affected step is skipped with a warning rather than
blocking the operation. Run `make setup` to install the expected local tools.
