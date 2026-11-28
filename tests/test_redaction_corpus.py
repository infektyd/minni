"""Cross-language redaction corpus verification for ``src/minni/redaction.py``."""

from __future__ import annotations

import json
from pathlib import Path

from minni.redaction import redact_paths, redact_secrets, redact_text, redact_value
import pytest

pytestmark = pytest.mark.gate

CORPUS_PATH = Path(__file__).resolve().parent / "fixtures" / "redaction_corpus.json"


def _expand(text: str) -> str:
    # Assemble synthetic secret fixtures at runtime so no literal token shape
    # sits in a tracked file (checked by scripts/check-public-content.sh).
    armour = "-" * 5
    priv_kind = "RSA " + "PRIVATE" + " KEY"
    tokens = {
        "{{SK_KEY}}": "sk-" + "TESTEXAMPLETOKEN0123456789",
        "{{GHP_TOKEN}}": "ghp_" + "TESTTESTTESTTESTTESTTESTTES",
        "{{GH_PAT}}": "github" + "_pat_" + "TESTTEST0TESTTESTTESTTESTTEST",
        "{{AWS_KEY}}": "AKIA" + "TESTTESTTESTTEST",
        "{{AWS_ASIA}}": "ASIA" + "TESTTESTTESTTEST",
        "{{SLACK_TOKEN}}": "xox" + "b-" + "0000000000-FAKEFAKEFAKE",
        "{{GOOGLE_KEY}}": "AIza" + "SyTESTEXAMPLEKEY0123456789",
        "{{PEM_BEGIN}}": f"{armour}BEGIN {priv_kind}{armour}",
        "{{PEM_END}}": f"{armour}END {priv_kind}{armour}",
    }
    out = text
    for placeholder, value in tokens.items():
        out = out.replace(placeholder, value)
    return out


def test_redaction_corpus_parity_python():
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    assert corpus["cases"], "corpus must not be empty"
    for case in corpus["cases"]:
        cid = case["id"]
        inp = _expand(case["input"])
        out, changed = redact_text(inp)
        assert changed is case["expect_changed"], f"{cid}: changed={changed}, out={out!r}"
        for needle in case["must_contain"]:
            exp = _expand(needle)
            assert exp in out, f"{cid}: expected {exp!r} in {out!r}"
        for forbidden in case["must_not_contain"]:
            forb = _expand(forbidden)
            assert forb not in out, f"{cid}: forbidden {forb!r} leaked in {out!r}"


def test_redact_paths_custom_placeholder_and_value_recursion():
    out, changed = redact_paths(
        "see /Users/someuser/a.txt and model.fmadapter",
        path_placeholder="[local-path]",
        adapter_placeholder="[adapter-file]",
    )
    assert changed is True
    assert "[local-path]" in out
    assert "[adapter-file]" in out
    assert "/Users/someuser" not in out
    assert "model.fmadapter" not in out

    secret_only, schanged = redact_secrets("password=topsecret99 /Users/someuser/a.txt")
    assert schanged is True
    assert "password=[REDACTED]" in secret_only
    assert "/Users/someuser/a.txt" in secret_only

    nested, nchanged = redact_value(
        {"a": ["password=topsecret99", "/home/someuser/x.log"], "n": 42},
        path_placeholder="[local-path]",
    )
    assert nchanged is True
    assert nested == {"a": ["password=[REDACTED]", "[local-path]"], "n": 42}


def test_safe_status_error_and_judge_delegate_without_leaking_secrets():
    from minni.afm_passes.judge import evaluate_deterministic_shield
    from minni.afm_provider import _safe_status_error

    ghp = _expand("{{GHP_TOKEN}}")
    akia = _expand("{{AWS_KEY}}")
    slack = _expand("{{SLACK_TOKEN}}")
    glpat = "gl" + "pat-" + "TESTTOKEN0123456789"

    err_out = _safe_status_error(
        f"upstream failed: {ghp} {akia} at /Users/someuser/work/a.db and custom.fmadapter"
    )
    assert err_out is not None
    assert ghp not in err_out
    assert akia not in err_out
    assert "/Users/someuser" not in err_out
    assert "custom.fmadapter" not in err_out
    assert "[adapter]" in err_out
    assert "[local-path]" in err_out

    for secret_val in (ghp, akia, slack, glpat):
        verdict = evaluate_deterministic_shield(f"captured token {secret_val} in prompt")
        assert verdict is not None
        assert verdict.decision == "redact"
        assert secret_val not in verdict.reason
        assert secret_val[:10] not in verdict.reason
        assert verdict.reason.startswith("secret pattern matched")
