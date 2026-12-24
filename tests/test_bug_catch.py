"""The planted bugs must be real: hidden tests catch each, coder tests miss each."""
from __future__ import annotations

import os
import sys

import pytest

from eval.bench_vs_claude_code import TASKS_DIR, run_hidden_tests
from eval.bug_catch.cases import CASES
from eval.bug_catch.run import _failing_tests, build


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_planted_bug_is_real_and_unnoticed(tmp_path, case):
    ws = str(tmp_path / "ws")
    _, removed = build(case, ws)
    assert not _failing_tests(ws)
    res = run_hidden_tests(ws, os.path.join(TASKS_DIR, case[1], "hidden"),
                           python=sys.executable, sandboxed=False)
    assert res["total"] and bool(res["failed"]) == bool(case[2]), res["output"][-500:]
    if not case[2]:
        assert removed == 0, "the coder's tests reject the correct solution"
