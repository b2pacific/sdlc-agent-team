"""Cache cleanup, Go paths, hidden budget, smaller verifier input."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

import pytest

from tests.integration.conftest import db, make_task  # noqa: F401
from utils.command_policy import DEFAULT_RISK_RULES
from utils.risk_checker import RiskChecker


# --------------------------------------------------------------------------- cleanup
class _Rules:
    def get_risk_rules(self):
        return [{"rule_id": i, "pattern": p, "description": d}
                for i, (_, p, d) in enumerate(DEFAULT_RISK_RULES)]

    def get_preexisting_files(self, _task_id):
        return ["app.py"]


@pytest.fixture()
def asks(tmp_path):
    if os.name == "nt":  # symlinks need extra rights on Windows; junctions don't
        subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_path / "out"), str(tmp_path.parent)],
                       check=True, capture_output=True)
    else:
        (tmp_path / "out").symlink_to(tmp_path.parent)
    rc = RiskChecker(_Rules(), "t", str(tmp_path))
    return lambda command: rc.check_command(command) is not None


@pytest.mark.parametrize("command", [
    "python3 -m pytest -q 2>&1 | tail -40; rm -rf __pycache__ .pytest_cache",
    "ls -la; pytest -q && rm -rf ./__pycache__ tests/__pycache__/ 2>/dev/null; git status",
    "cd pkg && pytest -q; rm -r -f __pycache__",
    "rm -rf __pycache__",
])
def test_cache_cleanup_needs_no_approval(asks, command):
    assert not asks(command)


@pytest.mark.parametrize("command", [
    "pytest -q; rm -rf src", "pytest -q; rm -rf __pycache__ src", "pytest; rm -rf __pycache__/..",
    "pytest; rm -rf ../__pycache__", "pytest; rm -rf /x/__pycache__", "pytest; rm -rf ~/__pycache__",
    "pytest; rm -rf $D/__pycache__", "pytest; rm -rf */__pycache__", "pytest; rm -rf out/__pycache__",
    "cd .. && rm -rf __pycache__", "cd /x; rm -rf __pycache__", "cd; rm -rf __pycache__",
    "cd $D && rm -rf __pycache__", "pytest; rm -rf __pycache__; rm -rf src",
    "pytest; rm -rf __pycache__ | rm -rf src", "pytest; rm -rf __pycache__x",
    "pytest; rm -rf my__pycache__", "pytest; rm -rf __pycache__ $(echo src)",
])
def test_everything_else_still_asks(asks, command):
    assert asks(command)


# --------------------------------------------------------------------------- budget
def _run(messages, budget):
    import utils.llm_client as lc

    async def stream():
        for m in messages:
            yield m

    async def main():
        lc.reset_task_cost()
        try:
            return await lc._collect_final_text(stream(), 5, 5, 5, budget_usd=budget)
        except lc.LlmTruncatedError as e:
            return e.reason, lc.get_task_cost()["cost_usd"]
    return asyncio.run(main())


def _msg(sdk, mid, block, tokens=100_000):      # $2 of output on Opus 5.6
    return sdk.AssistantMessage(content=[block], model="claude-opus-5-6", message_id=mid,
                                usage={"output_tokens": tokens})


def test_tool_loop_stops_at_its_budget_and_is_counted():
    sdk = pytest.importorskip("claude_agent_sdk")
    loop = [_msg(sdk, f"m{i}", sdk.ToolUseBlock(id=str(i), name="x", input={})) for i in range(9)]
    assert _run(loop, 5.0) == ("max_budget", pytest.approx(6.0))


def test_finished_answer_over_budget_is_kept():
    sdk = pytest.importorskip("claude_agent_sdk")
    done = sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                             num_turns=1, session_id="s", result="answer", total_cost_usd=2.0)
    assert _run([_msg(sdk, "m", sdk.TextBlock(text="answer")), done], 1.0) == "answer"


def test_model_is_not_told_its_budget():
    from utils.llm_client import _budget_option
    assert _budget_option("claude-opus-5-6", 3.0) == {}
    assert _budget_option("some-new-model", 3.0) == {"max_budget_usd": 3.0}


# --------------------------------------------------------------------------- the rest
def test_go_state_is_per_task_but_modules_are_shared(tmp_path):
    from utils import sandbox
    env = sandbox.sandbox_env({}, str(tmp_path), None)
    assert env["GOPATH"].startswith(sandbox.state_dir(str(tmp_path)))
    assert env["GOMODCACHE"] == os.path.realpath(os.path.expanduser("~/go/pkg/mod"))


def test_verifier_gets_case_titles_only(db):  # noqa: F811
    from orchestrator.agent_registry import _verifier_inputs
    from utils.result_types import QAResult
    task = make_task(db)
    case = {"case_id": "TC-1", "scenario": "adds", "target": "add", "inputs": "x" * 999}
    qa = QAResult(overall_status="passed", test_strategy="", summary="", test_cases=[case, "junk"])
    got = _verifier_inputs(task, {"qa": qa}, db)["qa_summary"]["test_cases"]
    assert got == [{"case_id": "TC-1", "scenario": "adds", "target": "add"}]
    assert "x" * 99 not in json.dumps(got)


def test_commit_messages_use_the_fast_model():
    from utils.model_router import model_for
    assert model_for("commit_message") == model_for("router")




def test_github_lists_come_back_as_json(monkeypatch):
    from utils.github_client import GitHubClient
    monkeypatch.setattr(GitHubClient, "_request", lambda *a, **k: [{"a": None}])
    assert json.loads(GitHubClient("bot", None, None).get_url("u")["content"]) == [{"a": None}]
