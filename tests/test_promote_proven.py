"""Tests for Rootside-First Promotion (`scripts/promote-proven.sh` and `.githooks/pre-push`)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.gate

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMOTE_SCRIPT = REPO_ROOT / "scripts" / "promote-proven.sh"
PRE_PUSH_HOOK = REPO_ROOT / ".githooks" / "pre-push"
CHECK_BOUNDARY = REPO_ROOT / "scripts" / "check-public-boundary.sh"
CHECK_MIGRATIONS = REPO_ROOT / "scripts" / "check-migrations.sh"


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )


@pytest.fixture()
def temp_git_repo(tmp_path: Path) -> Path:
    """Create a hermetic git repository wired with promote-proven.sh and pre-push hook."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test Operator")

    scripts_dir = repo / "scripts"
    scripts_dir.mkdir()
    if PROMOTE_SCRIPT.exists():
        shutil.copy2(PROMOTE_SCRIPT, scripts_dir / "promote-proven.sh")
    if CHECK_BOUNDARY.exists():
        shutil.copy2(CHECK_BOUNDARY, scripts_dir / "check-public-boundary.sh")
    if CHECK_MIGRATIONS.exists():
        shutil.copy2(CHECK_MIGRATIONS, scripts_dir / "check-migrations.sh")

    hooks_dir = repo / ".githooks"
    hooks_dir.mkdir()
    if PRE_PUSH_HOOK.exists():
        shutil.copy2(PRE_PUSH_HOOK, hooks_dir / "pre-push")

    migrations_dir = repo / "src" / "minni" / "migrations"
    migrations_dir.mkdir(parents=True)
    (migrations_dir / "001_init.sql").write_text("SELECT 1;\n", encoding="utf-8")

    # Fast deterministic Makefile shaped like the real one: `check` runs the
    # gate body through `promote-proven.sh --run-gate fast`. The body logs each
    # run, fails if `.gate-fail` exists, and edits README.md mid-run if
    # `.gate-mutate` exists.
    makefile = repo / "Makefile"
    makefile.write_text(
        ".PHONY: check check-full gate-fast gate-full gate-fast-scope\n"
        "check:\n"
        "\t@bash scripts/promote-proven.sh --run-gate fast\n"
        "check-full:\n"
        "\t@bash scripts/promote-proven.sh --run-gate full\n"
        "gate-fast:\n"
        "\t@echo 'ran-make-check' >> .make-check-runs\n"
        "\t@if [ -f .gate-mutate ]; then echo mutated >> README.md; fi\n"
        "\t@test ! -f .gate-fail\n"
        "gate-full:\n"
        "\t@echo 'ran-make-check-full' >> .make-check-runs\n"
        "\t@if [ -f .gate-mutate ]; then echo mutated >> README.md; fi\n"
        "\t@test ! -f .gate-fail\n"
        "gate-fast-scope:\n"
        "\t@echo 'unit fast scope, engine -m gate fast suite; full engine suite not run'\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".make-check-runs\n.gate-fail\n.gate-mutate\n", encoding="utf-8")
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")

    _git(repo, "add", ".gitignore", "README.md", "Makefile", "src/minni/migrations/001_init.sql")
    if (scripts_dir / "promote-proven.sh").exists():
        _git(repo, "add", "scripts/promote-proven.sh")
    if (scripts_dir / "check-public-boundary.sh").exists():
        _git(repo, "add", "scripts/check-public-boundary.sh")
    if (scripts_dir / "check-migrations.sh").exists():
        _git(repo, "add", "scripts/check-migrations.sh")
    if (hooks_dir / "pre-push").exists():
        _git(repo, "add", ".githooks/pre-push")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _run_script(
    repo: Path,
    *args: str,
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    script = repo / "scripts" / "promote-proven.sh"
    return subprocess.run(
        ["bash", str(script), *args],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
    )


def _stamp(repo: Path, env_overrides: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Stamp a receipt the only supported way: a real (fixture) fast gate run."""
    return _run_script(repo, "--run-gate", "fast", env_overrides=env_overrides)


def _receipt_lines(repo: Path) -> list[str]:
    path = repo / ".git" / ".proven-shas"
    return path.read_text(encoding="utf-8").strip().splitlines() if path.exists() else []


def test_promote_script_exists_and_matches_global_copy() -> None:
    """scripts/promote-proven.sh must exist as a real executable file matching ~/.agents/scripts/promote-proven.sh."""
    assert PROMOTE_SCRIPT.exists(), "scripts/promote-proven.sh is missing"
    assert not PROMOTE_SCRIPT.is_symlink(), "scripts/promote-proven.sh must not be a symlink"
    mode = PROMOTE_SCRIPT.stat().st_mode
    assert bool(mode & stat.S_IXUSR), "scripts/promote-proven.sh must be executable"

    global_script = Path.home() / ".agents" / "scripts" / "promote-proven.sh"
    if global_script.exists():
        assert not global_script.is_symlink()
        assert PROMOTE_SCRIPT.read_bytes() == global_script.read_bytes()


def test_receipt_stamping_via_run_gate_and_attest(temp_git_repo: Path) -> None:
    """--run-gate fast and --attest create .git/.proven-shas with '<tree_sha> <commit_sha> <ts> <tier>'."""
    expected_tree = _git(temp_git_repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    expected_commit = _git(temp_git_repo, "rev-parse", "HEAD").stdout.strip()
    receipt_path = temp_git_repo / ".git" / ".proven-shas"
    runs_file = temp_git_repo / ".make-check-runs"

    # 1. --run-gate fast runs the gate body and stamps tier `fast`
    res = _stamp(temp_git_repo)
    assert res.returncode == 0, res.stderr
    assert runs_file.read_text(encoding="utf-8").splitlines() == ["ran-make-check"]
    assert receipt_path.is_file() and not receipt_path.is_symlink()
    lines = _receipt_lines(temp_git_repo)
    assert len(lines) == 1
    parts = lines[0].split()
    assert len(parts) == 4
    assert parts[0] == expected_tree
    assert parts[1] == expected_commit
    assert int(parts[2]) > 1_700_000_000
    assert parts[3] == "fast"

    # 2. a passing gate on a dirty tree exits 0 but never stamps
    receipt_path.unlink()
    (temp_git_repo / "README.md").write_text("# Dirty\n", encoding="utf-8")
    dirty_res = _stamp(temp_git_repo)
    assert dirty_res.returncode == 0, dirty_res.stderr
    assert "no receipt stamped" in dirty_res.stdout
    assert not receipt_path.exists()
    _git(temp_git_repo, "checkout", "--", "README.md")

    # 3. --attest runs the verification gate when receipt is missing and stamps .proven-shas;
    #    a custom PROMOTE_VERIFY_CMD has unknown scope, so its tier is `custom` (untrusted)
    attest_res = _run_script(
        temp_git_repo,
        "--attest",
        env_overrides={"PROMOTE_VERIFY_CMD": "true"},
    )
    assert attest_res.returncode == 0, attest_res.stderr
    assert receipt_path.is_file()
    parts2 = _receipt_lines(temp_git_repo)[-1].split()
    assert parts2[0] == expected_tree
    assert parts2[1] == expected_commit
    assert parts2[3] == "custom"
    untrusted = _run_script(temp_git_repo, "--check-receipt")
    assert untrusted.returncode != 0
    assert "receipt-untrusted" in untrusted.stderr

    # 4. --attest without a custom command runs the Makefile fast gate body and stamps `fast`
    receipt_path.unlink()
    attest_make = _run_script(temp_git_repo, "--attest")
    assert attest_make.returncode == 0, attest_make.stderr
    assert _receipt_lines(temp_git_repo)[-1].split()[3] == "fast"
    check_ok = _run_script(temp_git_repo, "--check-receipt")
    assert check_ok.returncode == 0, check_ok.stderr
    assert "gate=fast" in check_ok.stdout


def test_receipts_come_only_from_a_real_passing_gate_run(temp_git_repo: Path) -> None:
    """Bug: `--stamp-only <any label>` wrote a receipt without running anything, and the
    receipt readers trusted any label. Now there is no hand-stamping path, a failing or
    tree-changing gate stamps nothing, and hand-written labels are rejected."""
    receipt_path = temp_git_repo / ".git" / ".proven-shas"
    tree_sha = _git(temp_git_repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    commit_sha = _git(temp_git_repo, "rev-parse", "HEAD").stdout.strip()

    # 1. the hand-stamp CLI path is gone
    for args in (("--stamp-only", "make-check"), ("--stamp-only=pre-push",)):
        hand = _run_script(temp_git_repo, *args)
        assert hand.returncode == 2, hand.stdout + hand.stderr
        assert "unknown argument" in hand.stderr
        assert not receipt_path.exists()

    # 2. --run-gate accepts only `fast` or `full`
    bad_tier = _run_script(temp_git_repo, "--run-gate", "bogus")
    assert bad_tier.returncode == 2
    assert not receipt_path.exists()

    # 3. a failing gate propagates its exit code and stamps nothing
    (temp_git_repo / ".gate-fail").write_text("x", encoding="utf-8")
    failed = _stamp(temp_git_repo)
    assert failed.returncode != 0
    assert "no receipt stamped" in failed.stderr
    assert not receipt_path.exists()
    (temp_git_repo / ".gate-fail").unlink()

    # 4. a gate that dirties the tree mid-run passes but stamps nothing
    (temp_git_repo / ".gate-mutate").write_text("x", encoding="utf-8")
    mutated = _stamp(temp_git_repo)
    assert mutated.returncode == 0, mutated.stderr
    assert "no receipt stamped" in mutated.stdout
    assert not receipt_path.exists()
    (temp_git_repo / ".gate-mutate").unlink()
    _git(temp_git_repo, "checkout", "--", "README.md")

    # 5. a hand-written receipt with a non-gate label is rejected by --check-receipt
    for label in ("make-check", "pre-push", "manual", "gate*?[a-z]"):
        receipt_path.write_text(f"{tree_sha} {commit_sha} {int(time.time())} {label}\n", encoding="utf-8")
        res = _run_script(temp_git_repo, "--check-receipt")
        assert res.returncode != 0, f"label {label!r} was trusted: {res.stdout}"
        assert "receipt-untrusted" in res.stderr
        assert "run make check" in res.stderr

    # 6. `make check` itself stamps tier fast, and that receipt is accepted
    receipt_path.unlink()
    made = subprocess.run(["make", "check"], cwd=temp_git_repo, text=True, capture_output=True)
    assert made.returncode == 0, made.stdout + made.stderr
    assert _receipt_lines(temp_git_repo)[-1].split()[3] == "fast"
    assert _run_script(temp_git_repo, "--check-receipt").returncode == 0


def test_run_gate_full_stamps_full_tier_receipt(temp_git_repo: Path) -> None:
    """--run-gate full runs `make gate-full` and stamps tier `full`, accepted by --check-receipt and --dry-run."""
    receipt_path = temp_git_repo / ".git" / ".proven-shas"
    runs_file = temp_git_repo / ".make-check-runs"

    res = _run_script(temp_git_repo, "--run-gate", "full")
    assert res.returncode == 0, res.stdout + res.stderr
    assert runs_file.read_text(encoding="utf-8").splitlines() == ["ran-make-check-full"]
    assert receipt_path.is_file()
    assert _receipt_lines(temp_git_repo)[-1].split()[3] == "full"

    check_ok = _run_script(temp_git_repo, "--check-receipt")
    assert check_ok.returncode == 0, check_ok.stderr
    assert "gate=full" in check_ok.stdout

    dry = _run_script(temp_git_repo, "--dry-run")
    assert dry.returncode == 0, dry.stderr
    assert "**Rootside receipt (full)**: full verification gate" in dry.stdout


def test_real_makefile_gate_full_ignores_engine_pytest_env() -> None:
    """ENGINE_PYTEST env var must not narrow `make gate-full` (would forge a tier=full receipt)."""
    env = os.environ.copy()
    env["ENGINE_PYTEST"] = "tests/test_obs.py -q"
    res = subprocess.run(
        ["make", "-C", str(REPO_ROOT), "-n", "gate-full"],
        env=env,
        text=True,
        capture_output=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "tests/test_obs.py" not in res.stdout
    assert "-m pytest tests -q" in res.stdout


def test_dry_run_pr_body_states_the_real_receipt_scope(temp_git_repo: Path) -> None:
    """The promotion PR body must say which gate tier ran and its scope, not 'Verified clean'."""
    assert _stamp(temp_git_repo).returncode == 0
    res = _run_script(temp_git_repo, "--dry-run")
    assert res.returncode == 0, res.stderr
    assert "Verified clean" not in res.stdout
    assert (
        "**Rootside receipt (fast)**: unit fast scope, engine -m gate fast suite; full engine suite not run"
        in res.stdout
    ), res.stdout


def test_check_receipt_happy_path_and_rejection_cases(temp_git_repo: Path) -> None:
    """--check-receipt exits 0 on fresh matching tree SHA and non-zero on missing/stale/changed/dirty/symlink."""
    receipt_path = temp_git_repo / ".git" / ".proven-shas"

    # Case A: missing .proven-shas -> non-zero
    missing_res = _run_script(temp_git_repo, "--check-receipt")
    assert missing_res.returncode != 0

    # Stamp a valid receipt -> --check-receipt exits 0 in <0.2s
    assert _stamp(temp_git_repo).returncode == 0
    t0 = time.monotonic()
    ok_res = _run_script(temp_git_repo, "--check-receipt")
    elapsed = time.monotonic() - t0
    assert ok_res.returncode == 0, ok_res.stderr
    assert "Fresh rootside receipt verified" in ok_res.stdout
    assert elapsed < 0.5

    # Case B: HEAD^{tree} changes (new commit with different tree) -> non-zero
    (temp_git_repo / "README.md").write_text("# Updated tree\n", encoding="utf-8")
    _git(temp_git_repo, "add", "README.md")
    _git(temp_git_repo, "commit", "-m", "change tree")
    changed_res = _run_script(temp_git_repo, "--check-receipt")
    assert changed_res.returncode != 0

    # Re-stamp for the new tree and verify it passes
    assert _stamp(temp_git_repo).returncode == 0
    assert _run_script(temp_git_repo, "--check-receipt").returncode == 0

    # Case C: receipt timestamp is older than PROVEN_TTL_SECONDS -> non-zero
    tree_sha = _git(temp_git_repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    commit_sha = _git(temp_git_repo, "rev-parse", "HEAD").stdout.strip()
    old_ts = int(time.time()) - 5
    receipt_path.write_text(f"{tree_sha} {commit_sha} {old_ts} fast\n", encoding="utf-8")
    expired_res = _run_script(
        temp_git_repo,
        "--check-receipt",
        env_overrides={"PROVEN_TTL_SECONDS": "1"},
    )
    assert expired_res.returncode != 0

    # Restore fresh receipt
    assert _stamp(temp_git_repo).returncode == 0

    # Case D1: tracked working tree dirty (unstaged modification) -> non-zero
    (temp_git_repo / "README.md").write_text("# Unstaged dirty\n", encoding="utf-8")
    dirty_unstaged = _run_script(temp_git_repo, "--check-receipt")
    assert dirty_unstaged.returncode != 0
    _git(temp_git_repo, "checkout", "--", "README.md")

    # Case D2: tracked working tree dirty (staged modification) -> non-zero
    (temp_git_repo / "README.md").write_text("# Staged dirty\n", encoding="utf-8")
    _git(temp_git_repo, "add", "README.md")
    dirty_staged = _run_script(temp_git_repo, "--check-receipt")
    assert dirty_staged.returncode != 0
    _git(temp_git_repo, "reset", "HEAD", "README.md")
    _git(temp_git_repo, "checkout", "--", "README.md")

    # Case E: .proven-shas is a symlink (TOCTOU/symlink guard rejects it) -> non-zero
    target_file = temp_git_repo / ".git" / "planted-target"
    target_file.write_text(receipt_path.read_text(encoding="utf-8"), encoding="utf-8")
    receipt_path.unlink()
    receipt_path.symlink_to(target_file)
    symlink_check = _run_script(temp_git_repo, "--check-receipt")
    assert symlink_check.returncode != 0
    assert "symlink" in symlink_check.stderr.lower()
    symlink_stamp = _stamp(temp_git_repo)
    assert symlink_stamp.returncode != 0
    assert "symlink" in symlink_stamp.stderr.lower()


def test_forbidden_files_and_public_boundary_grep_fallback(temp_git_repo: Path) -> None:
    """check-public-boundary.sh works without rg (grep -E fallback) and forbidden-files scan blocks scratch files."""
    # Run check-public-boundary.sh with PATH restricted to /usr/bin:/bin (no /opt/homebrew/bin/rg)
    env_no_rg = os.environ.copy()
    env_no_rg["PATH"] = "/usr/bin:/bin"
    boundary_ok = subprocess.run(
        ["bash", str(temp_git_repo / "scripts" / "check-public-boundary.sh")],
        cwd=temp_git_repo,
        env=env_no_rg,
        text=True,
        capture_output=True,
    )
    assert boundary_ok.returncode == 0, boundary_ok.stderr

    # Add an allowed .env.example -> passes --check-receipt
    (temp_git_repo / ".env.example").write_text("FOO=bar\n", encoding="utf-8")
    _git(temp_git_repo, "add", ".env.example")
    _git(temp_git_repo, "commit", "-m", "add .env.example")
    assert _stamp(temp_git_repo).returncode == 0
    assert _run_script(temp_git_repo, "--check-receipt", env_overrides={"PATH": "/usr/bin:/bin"}).returncode == 0

    # Add a forbidden scratch file pr_description.md -> --check-receipt fails even when stamped
    (temp_git_repo / "pr_description.md").write_text("scratch\n", encoding="utf-8")
    _git(temp_git_repo, "add", "pr_description.md")
    _git(temp_git_repo, "commit", "-m", "add forbidden pr_description.md")
    assert _stamp(temp_git_repo).returncode == 0
    forbidden_res = _run_script(temp_git_repo, "--check-receipt")
    assert forbidden_res.returncode != 0
    assert "pr_description.md" in forbidden_res.stderr


def test_pre_push_hook_skips_make_check_on_fresh_receipt_and_runs_when_missing_or_expired(
    temp_git_repo: Path,
    tmp_path: Path,
) -> None:
    """pre-push skips duplicate make check (<1s) when tree is freshly stamped, and runs make check when unstamped/expired."""
    fake_home = tmp_path / "fake_home"
    global_hooks = fake_home / ".config" / "git" / "hooks"
    global_hooks.mkdir(parents=True)
    global_stdin_log = fake_home / "global_hook_stdin.log"
    global_pre_push = global_hooks / "pre-push"
    global_pre_push.write_text(
        "#!/usr/bin/env bash\n"
        f"cat > '{global_stdin_log}'\n"
        "exit 0\n",
        encoding="utf-8",
    )
    global_pre_push.chmod(0o755)

    head_sha = _git(temp_git_repo, "rev-parse", "HEAD").stdout.strip()
    tree_sha = _git(temp_git_repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    zero_sha = "0" * 40
    stdin_payload = f"refs/heads/main {head_sha} refs/heads/promote/{head_sha[:8]} {zero_sha}\n"

    env = os.environ.copy()
    env["HOME"] = str(fake_home)

    # 1. Stamp fresh receipt -> pre-push skips make check in <1s and forwards stdin to global hook
    assert _stamp(temp_git_repo, env_overrides={"HOME": str(fake_home)}).returncode == 0
    runs_file = temp_git_repo / ".make-check-runs"
    runs_file.unlink()

    t0 = time.monotonic()
    res_skip = subprocess.run(
        ["bash", str(temp_git_repo / ".githooks" / "pre-push"), "origin", "https://example.invalid/repo.git"],
        cwd=temp_git_repo,
        env=env,
        input=stdin_payload,
        text=True,
        capture_output=True,
    )
    elapsed_skip = time.monotonic() - t0
    combined_skip = res_skip.stdout + res_skip.stderr
    assert res_skip.returncode == 0, combined_skip
    assert "Fresh rootside receipt verified" in combined_skip
    assert elapsed_skip < 1.0
    assert not runs_file.exists(), "make check should NOT have run when a fresh receipt was present"
    assert global_stdin_log.read_text(encoding="utf-8") == stdin_payload

    # 2. Expired receipt -> pre-push runs make check and refreshes receipt
    receipt_path = temp_git_repo / ".git" / ".proven-shas"
    old_ts = int(time.time()) - 10
    receipt_path.write_text(f"{tree_sha} {head_sha} {old_ts} fast\n", encoding="utf-8")
    env_expired = env.copy()
    env_expired["PROVEN_TTL_SECONDS"] = "1"
    res_expired = subprocess.run(
        ["bash", str(temp_git_repo / ".githooks" / "pre-push"), "origin", "https://example.invalid/repo.git"],
        cwd=temp_git_repo,
        env=env_expired,
        input=stdin_payload,
        text=True,
        capture_output=True,
    )
    assert res_expired.returncode == 0, res_expired.stdout + res_expired.stderr
    assert runs_file.exists() and runs_file.read_text(encoding="utf-8").splitlines() == ["ran-make-check"]

    # 3. Missing receipt -> pre-push runs make check and stamps .git/.proven-shas
    receipt_path.unlink()
    res_unstamped = subprocess.run(
        ["bash", str(temp_git_repo / ".githooks" / "pre-push"), "origin", "https://example.invalid/repo.git"],
        cwd=temp_git_repo,
        env=env,
        input=stdin_payload,
        text=True,
        capture_output=True,
    )
    assert res_unstamped.returncode == 0, res_unstamped.stdout + res_unstamped.stderr
    assert len(runs_file.read_text(encoding="utf-8").splitlines()) == 2
    assert receipt_path.is_file()
    assert f"{tree_sha} {head_sha} " in receipt_path.read_text(encoding="utf-8")
    assert _receipt_lines(temp_git_repo)[-1].split()[3] == "fast"


def _run_pre_push(repo: Path, env: dict[str, str], stdin_payload: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo / ".githooks" / "pre-push"), "origin", "https://example.invalid/repo.git"],
        cwd=repo,
        env=env,
        input=stdin_payload,
        text=True,
        capture_output=True,
    )


def test_pre_push_rejects_hand_labelled_receipts_and_missing_make(temp_git_repo: Path, tmp_path: Path) -> None:
    """Bug: pre-push trusted any receipt label (so a hand stamp skipped the gate) and
    exited 0 ('skipping') when make was missing. Now an untrusted label forces a real
    gate run, and a missing make refuses the push unless MINNI_SKIP_HOOKS=1."""
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    head_sha = _git(temp_git_repo, "rev-parse", "HEAD").stdout.strip()
    tree_sha = _git(temp_git_repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    stdin_payload = f"refs/heads/main {head_sha} refs/heads/main {'0' * 40}\n"
    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    receipt_path = temp_git_repo / ".git" / ".proven-shas"
    runs_file = temp_git_repo / ".make-check-runs"

    # 1. a fresh hand-labelled receipt is not trusted: the hook runs the gate
    receipt_path.write_text(f"{tree_sha} {head_sha} {int(time.time())} make-check\n", encoding="utf-8")
    res = _run_pre_push(temp_git_repo, env, stdin_payload)
    combined = res.stdout + res.stderr
    assert res.returncode == 0, combined
    assert "receipt-untrusted" in combined
    assert "Fresh rootside receipt verified" not in combined
    assert runs_file.read_text(encoding="utf-8").splitlines() == ["ran-make-check"]
    assert _receipt_lines(temp_git_repo)[-1].split()[3] == "fast"

    # 2. no make on PATH and no trusted receipt -> push refused
    receipt_path.unlink()
    bin_dir = tmp_path / "bin_no_make"
    bin_dir.mkdir()
    # Mirror the normal PATH except `make`.
    for path_dir in os.environ.get("PATH", "").split(os.pathsep):
        if not path_dir or not Path(path_dir).is_dir():
            continue
        for entry in Path(path_dir).iterdir():
            if entry.name in ("make", "gmake") or (bin_dir / entry.name).exists():
                continue
            if entry.is_file() and os.access(entry, os.X_OK):
                (bin_dir / entry.name).symlink_to(entry)
    assert shutil.which("make", path=str(bin_dir)) is None
    env_no_make = env.copy()
    env_no_make["PATH"] = str(bin_dir)
    no_make = _run_pre_push(temp_git_repo, env_no_make, stdin_payload)
    assert no_make.returncode != 0, no_make.stdout + no_make.stderr
    assert "make not found" in no_make.stderr

    # 3. the deliberate opt-out still works
    env_skip = env_no_make.copy()
    env_skip["MINNI_SKIP_HOOKS"] = "1"
    assert _run_pre_push(temp_git_repo, env_skip, stdin_payload).returncode == 0


def test_github_workflows_fast_pass_and_hygiene_guards() -> None:
    """Verify pr-hygiene.yml, ci.yml, and docker.yml wire the fast-pass and public boundary guards."""
    pr_hygiene = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "pr-hygiene.yml").read_text(encoding="utf-8"))
    ci_wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    docker_wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "docker.yml").read_text(encoding="utf-8"))

    hygiene_steps = pr_hygiene["jobs"]["forbidden-files"]["steps"]
    step_names = [s.get("name", "") for s in hygiene_steps]
    assert "Public boundary & migration guard" in step_names

    expected_if = "${{ !(github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository) }}"
    assert ci_wf["jobs"]["cloud-smoke"].get("if") == expected_if

    docker_on = docker_wf.get("on", docker_wf.get(True, {}))
    assert "pull_request" not in docker_on
    assert docker_on.get("push", {}).get("tags") == ["v*"]
    assert "workflow_dispatch" in docker_on
    assert "if" not in docker_wf["jobs"]["build"]

