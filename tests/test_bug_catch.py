"""The planted bugs must be real: hidden tests catch each, the session's own tests miss each."""
from __future__ import annotations

import pytest

from eval.bug_catch import run
from eval.bug_catch.cases import CASES


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_planted_bug_is_real_and_unnoticed(tmp_path, case):
    ws = str(tmp_path / "ws")
    _, removed = run.build(case, ws)
    assert not run._failing_tests(ws)
    assert bool(run.hidden_failures(ws, case[1])) == bool(case[2])
    if not case[2]:
        assert removed == 0, "the session's tests reject the correct solution"


def test_summary_counts_an_error_as_neither():
    row = {"case": "a", "bug": True, "verdict": "problems", "error": "", "cost": 1.0, "seconds": 1}
    text = run.summary([row, {**row, "verdict": "pass"}, {**row, "bug": False, "verdict": "pass"},
                        {**row, "error": "timed out"}])
    assert "Bugs caught: 1/2. Clean code wrongly rejected: 0/1. Errors: 1. Cost: $4.00." in text
