"""Rejections must carry their reasons, and work that is still valid must not be
paid for twice. No LLM calls: agents and SDK streams are faked."""
from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from orchestrator.skip_predicates import _is_doc_path, qa_unnecessary_for_docs_only
from tests.integration.conftest import db, make_task, wired_executor  # noqa: F401
from tests.integration.test_e2e_self_reliability import _agent, _passing_agents
from utils import workspace as uw
from utils.result_types import QAResult, VerificationResult
from utils.workspace_tools import WorkspaceToolRunner, clip_output


# --------------------------------------------------------------------------- pipeline
@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    import orchestrator.pipeline_executor as pe
    for mod in (pe, uw):
        monkeypatch.setattr(mod, "WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setattr(pe, "OUTPUTS_DIR", str(tmp_path / "outputs"))
    return tmp_path


class _Seq:
    """Returns each result in turn (then the last one), recording its inputs."""
    def __init__(self, *results):
        self.results, self.inputs = list(results), []

    def run(self, *a, **k):
        self.inputs.append(k)
        return self.results[min(len(self.inputs), len(self.results)) - 1]


def _run(db, qa, verifier):
    make_task(db, "t1", "build a calculator")
    agents = _passing_agents()
    good = agents["coding"].run()
    agents.update(coding=_Seq(good), qa=qa, verifier=verifier)
    del agents["test_designer"]         # not a stage of the build pipelines
    wired_executor("build_and_test", db, agents).execute("t1")
    return agents


OK_QA = QAResult(overall_status="passed", test_strategy="pytest", summary="2 passed")
BAD_QA = QAResult(overall_status="failed", test_strategy="pytest", summary="1 passed, 1 failed", results=[
    {"test_id": "TC-1", "name": "adds", "status": "passed", "command": "pytest t.py"},
    {"test_id": "TC-2", "name": "rounds", "status": "failed", "command": "pytest t.py",
     "error": "expected 2, got 3"}])
OK_V = VerificationResult(verdict="verified")
BAD_V = VerificationResult(
    verdict="unmet", unmet_criteria=["handles zero"],
    criteria=[{"criterion": "handles zero", "status": "unmet", "reason": "no guard"}],
    oracles=[{"criterion": "handles zero", "executed": True, "passed": False,
              "output": "ZeroDivisionError at calc.py:4"}])


def test_qa_failure_details_reach_coding_and_the_fix_is_retested(db, dirs):  # noqa: F811
    qa = _Seq(BAD_QA, OK_QA)
    agents = _run(db, qa, _Seq(OK_V))
    assert db.get_task("t1")["status"] == "qa_passed"
    retry = agents["coding"].inputs[1]
    assert retry["retry_count"] == 1
    assert "TC-2 rounds" in retry["previous_error"]
    assert "expected 2, got 3" in retry["previous_error"]
    assert len(qa.inputs) == 2                      # the fix is re-tested
    assert "test_cases" not in qa.inputs[0]         # QA designs its own
    assert "previous_report" not in qa.inputs[0]
    assert qa.inputs[1]["previous_report"]["results"][1]["name"] == "rounds"


def test_verifier_rejection_reaches_coding_and_qa_reruns(db, dirs):  # noqa: F811
    qa = _Seq(OK_QA)
    agents = _run(db, qa, _Seq(BAD_V, OK_V))
    assert db.get_task("t1")["status"] == "qa_passed"
    retry = agents["coding"].inputs[1]
    assert retry["retry_count"] == 1
    for text in ("handles zero", "no guard", "ZeroDivisionError at calc.py:4"):
        assert text in retry["previous_error"]
    assert len(qa.inputs) == 2


def test_kept_output_survives_a_failed_fix():
    from orchestrator.pipeline_context import PipelineContext
    from utils.result_types import PipelineStage
    # Pipelines saved before the design stage was dropped still resume with it.
    stages = [PipelineStage(agent=a) for a in ("coding", "test_designer", "qa")]
    at = {s.agent: i for i, s in enumerate(stages)}
    ctx = PipelineContext(stage_outputs={"coding": 1, "test_designer": 2, "qa": 3})
    ctx.reset_for_jump(at["coding"], at["qa"], stages, preserve=["test_designer"])
    ctx.reset_for_jump(at["coding"], at["coding"], stages)      # the fix failed too
    assert ctx.reuse == {"test_designer"} and ctx.stage_outputs == {"test_designer": 2}


def test_feedback_is_shown_even_if_it_quotes_an_infra_marker():
    from agents.coding.llm import _is_actionable_error
    assert _is_actionable_error("QA FAILED: x\n  error: hard timeout not applied")
    assert not _is_actionable_error("hard timeout 600s expired")


def test_retest_prompt_points_at_existing_tests(tmp_path):
    from agents.qa.llm import _build_qa_context
    args = ({"description": "d"}, [{"case_id": "TC-1"}], {}, str(tmp_path))
    assert "RE-TEST" not in _build_qa_context(*args)
    text = _build_qa_context(*args, previous_report={"summary": "s", "results": BAD_QA.results})
    assert "RE-TEST ROUND" in text and "pytest t.py" in text and "expected 2, got 3" in text


# --------------------------------------------------------------------------- files sent
@pytest.fixture()
def repo(tmp_path):
    def git(*a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              cwd=tmp_path, check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "far").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("a = 1\n")
    (tmp_path / "pkg" / "near.py").write_text("near = 1\n")
    (tmp_path / "far" / "big.py").write_text("x = 1\n" * 500)
    (tmp_path / "README.md").write_text("hi\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    task = {"task_id": "t", "workspace_path": str(tmp_path),
            "original_commit": git("rev-parse", "HEAD").strip()}
    return tmp_path, task


def test_changed_files_first_then_nearby_context(repo, monkeypatch):
    root, task = repo
    (root / "pkg" / "a.py").write_text("a = 2\n")
    (root / "test_new.py").write_text("def test(): pass\n")
    monkeypatch.setattr(uw, "RELATED_CONTEXT_MAX_CHARS", 100)
    assert list(uw.read_task_files(task)) == ["pkg/a.py", "pkg/near.py", "README.md"]
    assert "test_new.py" in uw.read_task_files(task, include_tests=True)
    monkeypatch.setattr(uw, "RELATED_CONTEXT_MAX_CHARS", 60_000)
    assert "far/big.py" in uw.read_task_files(task)         # small project: sent whole


def test_no_known_changes_sends_everything(repo):
    _, task = repo
    assert "far/big.py" in uw.read_task_files(task)
    assert "far/big.py" in uw.read_task_files({**task, "original_commit": "nope"})


def test_docs_only_skip_uses_changed_files(repo):
    root, task = repo
    steps = ["Updated README.md"]
    assert not qa_unnecessary_for_docs_only(steps, None, task)      # nothing changed
    (root / "README.md").write_text("hello\n")
    assert qa_unnecessary_for_docs_only(steps, None, task)
    (root / "pkg" / "a.py").write_text("a = 3\n")
    assert not qa_unnecessary_for_docs_only(steps, None, task)


@pytest.mark.parametrize("path,doc", [
    ("README.md", True), ("LICENSE", True), ("docs/notes.txt", True), ("CHANGELOG.txt", True),
    ("requirements.txt", False), ("docs/requirements.txt", False), ("CMakeLists.txt", False),
    ("docs/conf.py", False), ("license_check.py", False), ("Makefile", False),
])
def test_doc_paths(path, doc):
    assert _is_doc_path(path) is doc


# --------------------------------------------------------------------------- tools
def test_long_output_keeps_the_end():
    text = "start\n" + "ok\n" * 5000 + "1 failed: the actual error"
    out = clip_output(text, 600)
    assert out.startswith("start") and out.endswith("the actual error")
    assert "omitted" in out and len(out) < 700
    assert clip_output("short", 600) == "short"


def test_command_output_keeps_the_failure(tmp_path):
    (tmp_path / "log").write_text("ok\n" * 5000 + "FAILED test_x")
    r = WorkspaceToolRunner(str(tmp_path)).execute("run_command", {
        "command": "python3 -c \"print(open('log').read(), end='')\""})
    assert r["stdout"].endswith("FAILED test_x")


def test_long_file_can_be_read_in_parts(tmp_path):
    text = "".join(f"line {i}\n" for i in range(4000))
    (tmp_path / "f").write_text(text)
    run, got, start = WorkspaceToolRunner(str(tmp_path)), "", 1
    while start:
        r = run.execute("read_workspace_file", {"path": "f", "start_line": start})
        got, start = got + r["content"], r.get("next_line")
        assert r["truncated"] is bool(start)
    assert got == text


def test_edit_changes_only_the_match(tmp_path):
    run = WorkspaceToolRunner(str(tmp_path))
    f = tmp_path / "f.py"
    f.write_bytes(b"a = 1\r\nb = 1\r\n")
    edit = lambda **k: run.execute("edit_workspace_file", {"path": "f.py", **k})  # noqa: E731
    assert "2 times" in edit(old_text="= 1", new_text="= 2")["error"]
    assert "not found" in edit(old_text="zzz", new_text="")["error"]
    assert f.read_bytes() == b"a = 1\r\nb = 1\r\n"
    assert edit(old_text="a = 1\nb", new_text="a = 9\nb")["replaced"] == 1
    assert f.read_bytes() == b"a = 9\r\nb = 1\r\n"
    for path in ("../x", ".git/config"):
        assert "error" in run.execute("edit_workspace_file",
                                      {"path": path, "old_text": "a", "new_text": "b"})


def test_only_writers_get_the_edit_tool():
    from utils.workspace_tools import workspace_tools_for
    assert "edit_workspace_file" in workspace_tools_for("coding")
    assert "edit_workspace_file" not in workspace_tools_for("reviewer")


# --------------------------------------------------------------------------- scout
def test_scout_is_told_the_workspace(monkeypatch):
    import agents.context_scout.agent as mod
    seen = []
    monkeypatch.setattr(mod, "run_with_tools", lambda m, *a, **k: seen.append(m) or "{}")
    mod.ContextScoutAgent().run({"task_id": "t", "description": "d", "workspace_path": "/w/bank"})
    mod.ContextScoutAgent().run({"task_id": "t", "description": "d"})
    assert "/w/bank" in seen[0][1]["content"]
    assert "none is set" in seen[1][1]["content"]


# --------------------------------------------------------------------------- spend
def test_killed_call_is_counted_once_per_message():
    sdk = pytest.importorskip("claude_agent_sdk")
    import utils.llm_client as lc

    def msg(mid, out):
        return sdk.AssistantMessage(content=[], model="claude-opus-4-7", message_id=mid,
                                    usage={"input_tokens": 0, "output_tokens": out,
                                           "cache_creation_input_tokens": 1000,
                                           "cache_creation": {"ephemeral_1h_input_tokens": 1000}})

    async def hangs():
        yield msg("m1", 10)
        yield msg("m1", 1000)       # same message, fuller count
        yield msg("m2", 1000)
        await asyncio.sleep(30)

    async def main():
        lc.reset_task_cost()
        token = lc.current_agent.set("qa")
        try:
            with pytest.raises(lc.LlmIdleTimeoutError):
                await lc._collect_final_text(hangs(), 10, 0.2, 5)
            return lc.get_task_cost(), lc.get_stage_usage()
        finally:
            lc.current_agent.reset(token)

    cost, stages = asyncio.run(main())
    # 2 x (1000 output x $25 + 1000 one-hour cache writes x $10) per million
    assert cost["cost_usd"] == pytest.approx(0.07)
    assert stages["qa"]["output_tokens"] == 2000 and stages["qa"]["calls"] == 1


def test_reported_cost_is_not_estimated_again():
    sdk = pytest.importorskip("claude_agent_sdk")
    import utils.llm_client as lc

    async def stream():
        yield sdk.AssistantMessage(content=[sdk.TextBlock(text="hi")], model="claude-opus-4-7",
                                   message_id="m", usage={"output_tokens": 1_000_000})
        yield sdk.ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                is_error=False, num_turns=1, session_id="s", result="hi",
                                total_cost_usd=0.5, usage={"output_tokens": 7,
                                                           "cache_read_input_tokens": 3})

    async def main():
        lc.reset_task_cost()
        await lc._collect_final_text(stream(), 5, 5, 5)
        return lc.get_task_cost()

    cost = asyncio.run(main())
    assert cost["cost_usd"] == 0.5 and cost["cache_read_tokens"] == 3


def test_call_budget_is_capped_by_what_the_task_has_left():
    import contextvars
    import utils.llm_client as lc

    def check():
        lc.reset_task_cost(2.0)
        assert lc._call_budget(100) == 2.0 and lc._call_budget(0.5) == 0.5
        lc._accum_tokens(0, 0, 1.5)
        assert lc._call_budget(100) == pytest.approx(0.5)
        lc._accum_tokens(0, 0, 5)
        assert lc._call_budget(100) == lc._MIN_CALL_BUDGET_USD
        lc.reset_task_cost()
        assert lc._call_budget(100) == 100
    contextvars.copy_context().run(check)


def test_usage_by_stage_is_saved_and_adds_up(db, dirs):  # noqa: F811
    import utils.llm_client as lc
    db.create_task("t1", "d", metadata={"usage_by_stage": {"coding": {"calls": 2, "cost_usd": 1.0}}})
    agents = _passing_agents()
    result = agents["coding"].run()

    class Spender:
        def run(self, **k):
            lc._accum_tokens(1, 2, 0.25, cache_read=3)
            return result
    agents["coding"] = Spender()
    wired_executor("build_and_test", db, agents).execute("t1")
    row = db.get_task_metadata("t1")["usage_by_stage"]["coding"]
    assert row["calls"] == 3 and row["cost_usd"] == 1.25 and row["cache_read_tokens"] == 3
    out = json.loads((dirs / "outputs" / "t1.json").read_text())
    assert out["usage_by_stage"]["coding"] == row


# --------------------------------------------------------------------------- cost
def test_crash_in_qa_resumes_at_qa_when_there_is_no_design_stage(db, dirs):  # noqa: F811
    make_task(db, "t1", "build a calculator")
    agents = _passing_agents()
    agents.update(coding=_Seq(agents["coding"].run()), qa=_Seq(OK_QA), verifier=_Seq(OK_V))
    # reset_stale_tasks sends a task that died in qa back to the design stage
    wired_executor("build_and_test", db, agents).execute("t1", resume_from="test_designer")
    assert db.get_task("t1")["status"] == "qa_passed"
    assert agents["coding"].inputs == [] and len(agents["qa"].inputs) == 1


def test_qa_without_a_design_looks_for_gaps(monkeypatch, tmp_path):
    from agents.qa import llm
    seen = []
    monkeypatch.setattr(llm, "run_with_tools",
                        lambda messages, *a, **k: seen.append(messages[0]["content"]) or "{}")
    runner = type("R", (), {"definitions": []})()
    for cases in ([], [{"case_id": "TC-1"}]):
        llm.run_qa_loop({"description": "d"}, cases, {}, str(tmp_path), runner)
    assert seen == [llm.QA_GAPS_PROMPT, llm.QA_SYSTEM_PROMPT]
    assert "<<" not in seen[0] + seen[1]
    assert "existing tests don't prove" in seen[0] and "case_id" not in seen[0]


def test_router_and_memory_calls_count_towards_the_task(db):  # noqa: F811
    from orchestrator.orchestrator import Orchestrator
    from utils import llm_client
    make_task(db, "t1", "x")
    db.set_task_metadata("t1", {"cost_usd_total": 1.0, "keep": 1})
    orch = Orchestrator.__new__(Orchestrator)
    orch.db = db
    for name in ("router", "memory", "memory"):
        with orch._charged_to("t1", name):
            llm_client._accum_tokens(10, 5, 0.25)
    meta = db.get_task_metadata("t1")
    assert meta["cost_usd_total"] == 1.75 and meta["keep"] == 1
    assert meta["usage_by_stage"]["memory"]["calls"] == 2
    assert meta["usage_by_stage"]["router"]["cost_usd"] == 0.25


def test_coding_agents_commit_message_needs_no_model_call(monkeypatch, tmp_path):
    from agents.coding import git_manager
    git_manager.ensure_workspace_repo(str(tmp_path))
    monkeypatch.setattr(git_manager, "_generate_commit_message",
                        lambda *a: pytest.fail("a model was asked for the message"))
    (tmp_path / "a.py").write_text("x = 1\n")
    git_manager.commit_changes("t1", str(tmp_path), message="feat: add a\n\nbody")
    log = subprocess.run(["git", "log", "-1", "--format=%B"], cwd=tmp_path,
                         capture_output=True, text=True).stdout.strip()
    assert log == "feat: add a"
