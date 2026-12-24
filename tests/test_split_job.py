"""A split task: parts only code, the task itself joins and checks once, everything
shares one budget, and it is done only when its parts are. Real orchestrator and
database; the stages and the LLM are faked."""
from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import pytest

import agents.decomposer.agent as dc
import config
import orchestrator.pipeline_executor as pe
import orchestrator.router as router
from orchestrator.orchestrator import Orchestrator
from tests.integration.conftest import db  # noqa: F401
from utils import llm_client, task_inbox
from utils.escalation import resume_escalated_task
from utils.result_types import CodingResult, QAResult, VerificationResult


def _plan(*subs, aggregation=None):
    return json.dumps({"should_decompose": True, "summary": "s", "aggregation": aggregation,
                       "subtasks": [dict(sub_id=i, description=f"build {i}", depends_on=list(d),
                                         pipeline_hint=h) for i, d, h in subs]})


@pytest.fixture()
def job(db, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DECOMPOSITION_ENABLED", "true")
    monkeypatch.setenv("CONTEXT_SCOUT_ENABLED", "false")
    importlib.reload(config)
    importlib.reload(router)
    monkeypatch.setattr("config.OUTPUTS_DIR", str(tmp_path))
    monkeypatch.setattr(pe, "OUTPUTS_DIR", str(tmp_path))
    monkeypatch.setattr(pe, "TASK_COST_CEILING_USD", 2.0)
    orch = Orchestrator(db)
    log, budgets, cost = [], {}, {"each": 0.1}

    def stage(name, result):
        def run(task=None, **kw):
            task_id = task["task_id"]
            log.append((name, task_id))
            budgets[task_id] = llm_client._task_cost.get().budget_usd
            llm_client._accum_tokens(1, 1, cost["each"])
            return result(task_id) if callable(result) else result
        return SimpleNamespace(run=run)
    orch._agents.update(
        coding=stage("coding", lambda t: CodingResult(success=t not in job.broken, error="no")),
        qa=stage("qa", QAResult(overall_status="passed", test_strategy="", summary="")),
        verifier=stage("verifier", VerificationResult()),
        research=stage("research", lambda t: pytest.fail("not expected")))
    orch._pool = SimpleNamespace(submit=lambda fn, task_id: fn(task_id))    # no threads
    orch._post_pipeline = lambda _t: None
    monkeypatch.setattr(pe.PipelineExecutor, "_escalate_or_fail", lambda self, t, a, why, **k: (
        log.append(("ask", t)), db.update_task_fields(t, status="needs_input", resume_from=a)))

    def start(plan, **kw):
        monkeypatch.setattr(dc, "call_llm", lambda *a, **k: plan)
        db.create_task("job", "Pipeline type: decompose\n\nbuild app.py", **kw)

    def step():
        """One dispatch round: whatever is ready runs."""
        del log[:]
        orch._dispatch_ready_tasks()
        return list(log)
    job = SimpleNamespace(db=db, start=start, step=step, budgets=budgets, cost=cost, broken=(),
                          status=lambda t="job": db.get_task(t)["status"], out=tmp_path)
    yield job
    monkeypatch.setenv("DECOMPOSITION_ENABLED", "false")
    importlib.reload(config)
    importlib.reload(router)


CODE = _plan(("a", (), "full_sdlc"), ("b", (), "build_and_test"), ("c", ("a",), "qa_only"))


def test_parts_only_code_and_the_result_is_checked_once(job):
    job.start(CODE)
    assert job.step() == [] and job.status() == "pending"       # split, not done
    assert job.step() == [("coding", "job__a"), ("coding", "job__b"), ("coding", "job__c")]
    assert job.status() == "pending"
    assert job.step() == [("coding", "job"), ("qa", "job"), ("verifier", "job")]
    assert job.status() == "completed"
    out = json.loads((job.out / "job.json").read_text())
    assert out["parts"] == dict.fromkeys(["job__a", "job__b", "job__c"], "completed")
    assert out["cost_usd_total"] == 0.3 and out["job_cost_usd_total"] == 0.6
    assert job.step() == []


def test_a_failed_part_fails_the_task(job):
    job.start(CODE)
    job.step()
    job.db.update_task_status("job__b", "failed")
    job.step()
    assert job.status() == "failed"


def test_cancelling_the_task_stops_its_parts(job):
    job.start(CODE)
    job.step()
    task_inbox.post_cancel("job", "stop", "user", job.db)
    assert job.step() == [] and job.status("job__a") == "cancelled"


def test_everything_shares_one_budget(job):
    job.start(CODE)
    job.step()
    job.cost["each"] = 0.9
    job.step()
    assert job.budgets["job__a"] == pytest.approx(1.0)          # a and b can run: half each
    assert job.budgets["job__b"] == pytest.approx(0.55)         # b and c share what a left
    # a + b spent $1.80 and c started with $0.20, so $2.70 in all: over the $2 limit.
    assert job.step() == [("ask", "job")] and job.status() == "needs_input"
    resume_escalated_task("job", "go on", job.db)
    job.cost["each"] = 0.1
    assert job.step() == [("coding", "job"), ("qa", "job"), ("verifier", "job")]
    assert job.budgets["job"] == pytest.approx(2.0) and job.status() == "completed"


def test_a_part_over_budget_asks_and_the_answer_counts_for_the_whole_job(job):
    job.start(_plan(("a", (), "plan_and_build"), ("b", ("a",), "plan_and_build")))
    job.step()
    job.cost["each"] = 2.5
    assert job.step() == [("coding", "job__a"), ("ask", "job__b")]
    resume_escalated_task("job__b", "go on", job.db)
    job.cost["each"] = 0.1
    assert job.step() == [("coding", "job__b")]
    assert job.step()[0] == ("coding", "job") and job.status() == "completed"


def test_one_code_part_is_not_split_off(job):
    job.start(_plan(("a", (), "full_sdlc")))
    assert job.step() == [("coding", "job"), ("qa", "job"), ("verifier", "job")]
    assert job.db.get_parts("job") == [] and job.status() == "completed"


def test_work_without_code_is_not_built_or_tested(job):
    job.start(_plan(("a", (), "spec_only"), ("b", (), "spec_only"), aggregation="combine"))
    job.step()
    assert job.db.get_parts("job") == ["job__a", "job__b", "job__aggregate"]
    for part in job.db.get_parts("job"):
        job.db.update_task_status(part, "completed")
    assert job.step() == [] and job.status() == "completed"


def test_parts_start_from_what_the_task_waited_for_and_are_planned_once(job):
    job.db.create_task("before", "x")
    job.db.update_task_status("before", "completed")
    job.start(CODE, depends_on=["before"])
    job.step()
    assert job.db.get_dependencies("job__c") == ["before", "job__a"]
    job.db.update_task_fields("job", resume_from="decomposer")
    for part in job.db.get_parts("job"):
        job.db.update_task_status(part, "completed")
    job.step()                                                  # sent back to the first stage
    assert len(job.db.get_parts("job")) == 3 and job.status() == "pending"
    assert job.step()[0] == ("coding", "job")
