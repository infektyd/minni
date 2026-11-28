"""Workflow-shape invariants for PR Hygiene.

SEC-G4 (#235): the content scan reads a repo SECRET, and GitHub withholds
secrets from fork PRs. While it lived inside `forbidden-files` it emitted a
::notice:: and `exit 0` on exactly the PRs it exists for — inside the ONLY
check required for merge. A green "Forbidden Files" therefore meant two
different things depending on who opened the PR, and the fork case was the one
where it meant nothing.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.gate

ROOT = Path(__file__).resolve().parents[1]
HYGIENE = ROOT / ".github" / "workflows" / "pr-hygiene.yml"


def _doc() -> dict:
    return yaml.safe_load(HYGIENE.read_text(encoding="utf-8"))


def _triggers(doc: dict) -> dict:
    return doc.get("on") or doc[True]


def _job_containing(needle: str) -> tuple[str, dict]:
    for name, job in _doc()["jobs"].items():
        for step in job.get("steps") or []:
            if needle in str(step.get("run", "")):
                return name, job
    raise AssertionError(f"no job runs a step containing {needle!r}")


def test_content_scan_is_not_inside_the_required_file_check():
    """The whole point of the split: one check, one meaning."""
    content_job, _ = _job_containing("FORBIDDEN_CONTENT_PATTERN")
    files_job, _ = _job_containing("No forbidden files in PR diff")
    assert content_job != files_job, (
        "the content scan is back inside the file check, so a green "
        "'Forbidden Files' again means different things on fork and same-repo PRs"
    )


def test_content_check_skips_forks_at_job_level_not_inside_the_step():
    """A job-level skip is reported by GitHub as a distinct `skipped`
    conclusion; an `exit 0` inside the step is reported as SUCCESS. That is
    reporting honesty, not enforcement — GitHub counts a skipped required check
    as satisfied, which is why enforcement comes from the needs-edge instead."""
    _, job = _job_containing("FORBIDDEN_CONTENT_PATTERN")
    # EXACT, not a pair of substring checks: flipping `==` to `!=` satisfies
    # both substrings while inverting enforcement completely — the scan would
    # then run only on forks, where it hard-fails on the missing secret, and
    # same-repo PRs would skip it entirely.
    condition = str(job.get("if", "")).strip()
    assert condition == (
        "github.event.pull_request.head.repo.full_name == github.repository"
    ), f"content job guard is not the same-repo condition: {condition!r}"


def test_missing_secret_on_a_same_repo_pr_fails_rather_than_passes():
    """Forks are already excluded by the job-level guard, so reaching the empty
    branch means a misconfiguration. The standing rule is that a gate must
    never pass by not checking."""
    _, job = _job_containing("FORBIDDEN_CONTENT_PATTERN")
    run = next(s["run"] for s in job["steps"] if "FORBIDDEN_CONTENT_PATTERN" in str(s.get("run", "")))
    guard = run[run.index('if [ -z "${FORBIDDEN_CONTENT_PATTERN:-}" ]'):]
    # The closing `fi` on a line of its own — a bare `index("fi")` matches
    # inside "misconfiguration" in the comment and truncates the body.
    end = next(i for i, line in enumerate(guard.splitlines()) if line.strip() == "fi")
    body = "\n".join(guard.splitlines()[:end])
    assert "exit 1" in body, "an unset pattern still passes the content gate"
    assert "exit 0" not in body, "an unset pattern still exits 0"
    assert "::error::" in body, "the failure is not annotated as an error"


def test_the_file_scan_still_runs_on_forks():
    """It needs no secret, and it is the check required for merge — narrowing
    it to same-repo PRs would leave forks with no hygiene gate at all.

    `if: always()` is expected and required: the job depends on the content job,
    and a skipped dependency would otherwise skip this one too. What must NOT
    appear is a same-repo narrowing."""
    _, job = _job_containing("No forbidden files in PR diff")
    condition = str(job.get("if", "")).strip()
    assert "head.repo" not in condition, "the file scan must not skip forks"
    if job.get("needs"):
        # `always()` and `!cancelled()` both keep this job running when the
        # dependency is skipped, which is the property that matters.
        # The fatal combination is `needs` with NO condition: a skipped
        # dependency skips the dependent, so on every fork PR the only
        # protection-required hygiene context would itself be skipped — and
        # GitHub counts a skipped required check as satisfied. Fork PRs would
        # get no file scan and no content scan, silently.
        assert condition in ("always()", "${{ !cancelled() }}", "!cancelled()"), (
            f"job depends on {job['needs']} but its condition is {condition!r}; "
            "a skipped dependency would skip the required check itself"
        )
    else:
        assert condition == "", f"file scan narrowed by: {condition!r}"


def test_the_required_check_consumes_the_content_verdict():
    """The split moved a blocking failure onto a context nobody enforces.
    Branch protection requires Forbidden Files and Free public cloud smoke
    — not Forbidden Content — so without this the
    content gate could fail and the PR would still merge."""
    files_job_name, files_job = _job_containing("No forbidden files in PR diff")
    content_job_name, _ = _job_containing("FORBIDDEN_CONTENT_PATTERN")
    needs = files_job.get("needs")
    needs = [needs] if isinstance(needs, str) else (needs or [])
    assert content_job_name in needs, (
        f"{files_job_name} does not depend on {content_job_name}, so a content "
        "failure lands only on a context branch protection does not require"
    )
    verdict = next(
        (s for s in files_job["steps"] if "needs." in str(s.get("env", ""))), None
    )
    assert verdict, "no step consumes the content job's result"

    # The subprocess below supplies CONTENT_RESULT itself, so without this the
    # step could read a hardcoded value — or an unrelated `needs.` expression —
    # and every execution assertion would still pass while enforcement is off.
    assert verdict["env"]["CONTENT_RESULT"] == (
        "${{ needs.forbidden-content.result }}"
    ), f"verdict step is not bound to the content job: {verdict['env']!r}"
    # A step-level condition is invisible to an isolated execution: `if: false`
    # disables enforcement in CI while the test still passes.
    assert "if" not in verdict, (
        f"verdict step carries a condition that could disable it: {verdict.get('if')!r}"
    )

    # BEHAVIOURAL, not a grep. Substring assertions on this step say nothing
    # about WHICH branch carries the exit: inverting the case arms reverses
    # enforcement completely (content failures merge, forks go hard-red) and
    # every string assertion still passes.
    for result, should_pass in (
        ("success", True),
        ("skipped", True),      # fork: reported, not enforced — see the docstring
        ("failure", False),
        ("cancelled", False),
        ("", False),
        ("bogus", False),
        ("SUCCESS", False),
    ):
        rc = subprocess.run(
            ["bash", "-c", verdict["run"]],
            env={"CONTENT_RESULT": result, "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True,
        ).returncode
        assert (rc == 0) is should_pass, (
            f"verdict step returned {rc} for content result {result!r}; "
            f"expected {'pass' if should_pass else 'fail'}"
        )


def test_workflow_triggers_are_pinned():
    """The content job's guard reads github.event.pull_request. On any event
    without that context — merge_group, workflow_dispatch — the expression is
    false and the scan silently never runs, including for same-repo PRs."""
    assert set(_triggers(_doc())) == {"pull_request"}, (
        "a new trigger would make the content job's same-repo guard "
        "unconditionally false; re-derive the guard before adding one"
    )


@pytest.mark.parametrize("job_name", ["forbidden-files", "forbidden-content"])
def test_both_jobs_are_bounded_and_credential_free(job_name):
    job = _doc()["jobs"][job_name]
    assert job.get("timeout-minutes"), f"{job_name} has no timeout"
    checkout = next(
        s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout")
    )
    assert (checkout.get("with") or {}).get("persist-credentials") is False
    assert (checkout.get("with") or {}).get("fetch-depth") == 0, (
        f"{job_name}: merge-base needs full history"
    )
