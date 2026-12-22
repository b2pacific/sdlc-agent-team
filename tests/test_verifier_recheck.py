"""The verifier must not send correct code back because its own test is wrong, and
must not let a real failure go. Oracles really run (sandboxed); LLM calls are faked."""
from __future__ import annotations

import asyncio

import pytest

import agents.verifier.agent as mod
from agents.verifier.agent import VerifierAgent, format_verifier_feedback

CODE = "def add(a, b):\n    return a + b\n"
GOOD = "from calc import add\nassert add(2, 3) == 5\n"
WRONG = "from calc import add\nassert add(2, 3) == 6\n"
CRASH = "import sys\nX = sys.no_such_feature\n"


@pytest.fixture()
def run(tmp_path, monkeypatch):
    (tmp_path / "calc.py").write_text(CODE)
    calls = []

    def go(tests, recheck=None, status="satisfied"):
        monkeypatch.setattr(mod, "verify", lambda *a, **k: {
            "criteria": [{"criterion": "adds", "status": status, "reason": "r"}],
            "oracles": [{"criterion": c, "feasible": True, "path": f"verify_oracle_{i}.py",
                         "content": t, "run_command": f"python3 verify_oracle_{i}.py"}
                        for i, (c, t) in enumerate(tests)]})

        def fake(task, failures, **k):
            calls.append((failures, k))
            if isinstance(recheck, Exception):
                raise recheck
            return {f["id"]: {"id": f["id"], **recheck} for f in failures}
        monkeypatch.setattr(mod, "recheck_tests", fake)
        return VerifierAgent().run({"task_id": "t", "description": "d",
                                    "workspace_path": str(tmp_path)},
                                   acceptance_criteria=["adds"])
    go.calls, go.dir = calls, tmp_path
    return go


@pytest.mark.parametrize("bad", [WRONG, CRASH])
def test_wrong_test_is_corrected_and_rerun(run, bad):
    res = run([("adds", bad)], {"verdict": "test_wrong", "fixed_content": GOOD})
    assert res.verdict == "verified" and res.oracles[0]["passed"] is True
    failures, kw = run.calls[0]
    assert failures[0]["test_file"] == bad and failures[0]["output"]
    assert kw["runtime"].startswith("Python 3")
    assert not list(run.dir.glob("verify_oracle*"))


# 2 is what pytest returns when a test file does not load.
@pytest.mark.parametrize("fix", ["", "raise SystemExit(2)\n"])
def test_wrong_test_without_a_usable_fix_is_dropped(run, fix):
    res = run([("adds", CRASH)], {"verdict": "test_wrong", "fixed_content": fix})
    assert res.verdict == "verified" and res.oracles[0]["executed"] is False


def test_corrected_test_that_still_fails_counts(run):
    res = run([("adds", CRASH)], {"verdict": "test_wrong", "fixed_content": WRONG})
    assert res.unmet_criteria == ["adds"]


@pytest.mark.parametrize("answer", [
    {"verdict": "code_wrong", "working": "2+3 must be 6"},
    {"verdict": "unclear"}, {}, ValueError("bad json")])
def test_failure_stands_unless_the_test_is_shown_wrong(run, answer):
    res = run([("adds", WRONG)], answer)
    assert res.verdict == "unmet"
    if isinstance(answer, dict) and answer.get("working"):
        assert "2+3 must be 6" in format_verifier_feedback(res)


def test_no_recheck_when_review_agrees_or_nothing_failed(run):
    assert run([("adds", WRONG)], {}, status="unmet").verdict == "unmet"
    assert run([("adds", GOOD)], {}).verdict == "verified"
    assert run.calls == []


def test_failure_is_not_hidden_by_a_passing_example(run):
    code_wrong = {"verdict": "code_wrong"}
    assert run([("adds", GOOD), ("other", WRONG)], code_wrong).unmet_criteria == ["other"]
    assert run([("adds", GOOD), ("adds", WRONG)], code_wrong).unmet_criteria == ["adds"]


@pytest.mark.parametrize("with_tools", [False, True])
def test_agents_never_load_the_users_connectors(monkeypatch, with_tools):
    sdk = pytest.importorskip("claude_agent_sdk")
    import utils.llm_client as lc
    seen = []

    async def fake_query(prompt, options):
        seen.append(options)
        yield sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                is_error=False, num_turns=1, session_id="s", result="ok")
    monkeypatch.setattr(sdk, "query", fake_query)
    asyncio.run(lc._sdk_run_with_tools("p", "s", [], None, "m") if with_tools
                else lc._sdk_call("p", "s", "m"))
    assert "strict-mcp-config" in seen[0].extra_args
    assert seen[0].can_use_tool is not None
