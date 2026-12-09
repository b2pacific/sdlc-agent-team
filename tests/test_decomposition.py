"""Workstream E — auto task-decomposition.

Covers: registration, plan parse + sanitize (dedupe ids, prune dangling deps),
DAG materialization (child tasks + depends_on edges + depth/lineage metadata),
aggregation task, single-task passthrough, and the fan-out + depth guards.
Router gating (template presence, keyword rule, depth backstop) is covered by
the flag-on/off reload test at the end.
"""
from __future__ import annotations

import importlib
import os

import pytest


@pytest.fixture
def db(tmp_path):
    os.environ["DB_PATH"] = str(tmp_path / "test.db")
    from db.schema import init_db
    from db.manager import DatabaseManager
    init_db(str(tmp_path / "test.db"))
    return DatabaseManager(str(tmp_path / "test.db"))


def _fake_llm(payload_json: str):
    def _call(messages, model=None, agent=None, **kw):
        return payload_json
    return _call


# --------------------------------------------------------------------------- registration
class TestRegistration:
    def test_registered(self):
        from orchestrator.agent_registry import registry
        from utils.result_types import DecompositionResult
        reg = registry.get("decomposer")
        assert reg is not None and reg.output_type is DecompositionResult
        assert reg.status_label == "decomposing"

    def test_tier_and_status(self):
        from utils.model_router import AGENT_TIERS
        from utils.task_status import IN_PROGRESS_STATUSES, TaskStatus
        assert AGENT_TIERS["decomposer"] == "smart"
        assert TaskStatus.DECOMPOSING in IN_PROGRESS_STATUSES


# --------------------------------------------------------------------------- materialization
_DAG = """
{"should_decompose": true, "summary": "split",
 "subtasks": [
   {"sub_id": "core", "description": "build the core module", "depends_on": [], "pipeline_hint": "full_sdlc"},
   {"sub_id": "cli", "description": "add a CLI", "depends_on": ["core"], "pipeline_hint": "build_and_test"}
 ],
 "aggregation": "integrate and verify end-to-end", "aggregation_pipeline_hint": "build_and_test"}
"""


class TestMaterialize:
    def test_creates_dag_with_edges_and_metadata(self, db, monkeypatch):
        import agents.decomposer.agent as dc
        monkeypatch.setattr(dc, "call_llm", _fake_llm(_DAG))
        db.create_task("proj", "build a thing with a CLI")

        result = dc.DecomposerAgent(db).run({"task_id": "proj", "description": "build a thing with a CLI"})

        assert result.should_decompose is True
        assert set(result.spawned_task_ids) == {"proj__core", "proj__cli", "proj__aggregate"}
        for cid in result.spawned_task_ids:
            assert db.task_exists(cid)

        # depends_on edges: cli waits on core; aggregate waits on everything.
        assert db.deps_satisfied("proj__core") is True      # no deps
        assert db.deps_satisfied("proj__cli") is False       # waits on core
        assert db.deps_satisfied("proj__aggregate") is False
        db.update_task_status("proj__core", "completed")
        assert db.deps_satisfied("proj__cli") is True

        # lineage metadata
        meta = db.get_task_metadata("proj__core")
        assert meta["parent_task_id"] == "proj" and meta["depth"] == 1

        # pipeline hint carried into child description
        assert "Pipeline type: full_sdlc" in db.get_task("proj__core")["description"]

    def test_single_task_passthrough(self, db, monkeypatch):
        import agents.decomposer.agent as dc
        payload = ('{"should_decompose": false, "summary": "atomic",'
                   ' "subtasks": [{"sub_id": "1", "description": "just do it",'
                   ' "depends_on": [], "pipeline_hint": "full_sdlc"}], "aggregation": null}')
        monkeypatch.setattr(dc, "call_llm", _fake_llm(payload))
        db.create_task("solo", "do one thing")

        result = dc.DecomposerAgent(db).run({"task_id": "solo", "description": "do one thing"})
        assert result.spawned_task_ids == ["solo__1"]
        assert not any(cid.endswith("__aggregate") for cid in result.spawned_task_ids)

    def test_idempotent_on_rerun(self, db, monkeypatch):
        import agents.decomposer.agent as dc
        monkeypatch.setattr(dc, "call_llm", _fake_llm(_DAG))
        db.create_task("proj", "x")
        r1 = dc.DecomposerAgent(db).run({"task_id": "proj", "description": "x"})
        r2 = dc.DecomposerAgent(db).run({"task_id": "proj", "description": "x"})
        assert set(r1.spawned_task_ids) == set(r2.spawned_task_ids)  # no duplicates


# --------------------------------------------------------------------------- guards
class TestGuards:
    def test_fan_out_cap(self, db, monkeypatch):
        import agents.decomposer.agent as dc
        monkeypatch.setattr(dc, "MAX_SUBTASKS", 2)
        subs = ",".join(
            f'{{"sub_id":"s{i}","description":"d{i}","depends_on":[],"pipeline_hint":"plan_and_build"}}'
            for i in range(5)
        )
        payload = f'{{"should_decompose": true, "summary": "many", "subtasks": [{subs}], "aggregation": null}}'
        monkeypatch.setattr(dc, "call_llm", _fake_llm(payload))
        db.create_task("big", "lots")

        result = dc.DecomposerAgent(db).run({"task_id": "big", "description": "lots"})
        # only MAX_SUBTASKS children created, and the drop is recorded (not silent)
        assert len([t for t in result.spawned_task_ids if not t.endswith("__aggregate")]) == 2
        assert any("fan-out capped" in w for w in result.warnings)

    def test_depth_cap_collapses(self, db, monkeypatch):
        import agents.decomposer.agent as dc
        monkeypatch.setattr(dc, "MAX_DECOMPOSITION_DEPTH", 1)
        monkeypatch.setattr(dc, "call_llm", _fake_llm(_DAG))
        # a child at depth 1 (== cap) must not split further
        db.create_task("proj__core", "build core",
                       metadata={"parent_task_id": "proj", "depth": 1})

        result = dc.DecomposerAgent(db).run(
            {"task_id": "proj__core", "description": "build core"})
        assert result.should_decompose is False
        assert len([t for t in result.spawned_task_ids if not t.endswith("__aggregate")]) == 1
        assert any("max decomposition depth" in w for w in result.warnings)

    def test_sanitize_dedupes_and_prunes(self):
        import agents.decomposer.agent as dc
        from utils.result_types import SubTaskSpec
        agent = dc.DecomposerAgent(None)
        subs = [
            SubTaskSpec(sub_id="A B", description="one", depends_on=["ghost"]),
            SubTaskSpec(sub_id="a-b", description="two", depends_on=["a-b"]),  # dup id + self-dep
            SubTaskSpec(sub_id="ok", description="", depends_on=[]),           # empty desc dropped
        ]
        out = agent._sanitize(subs)
        ids = [s.sub_id for s in out]
        assert len(out) == 2 and len(set(ids)) == 2          # empty dropped, ids unique
        for s in out:
            assert "ghost" not in s.depends_on               # dangling pruned
            assert s.sub_id not in s.depends_on              # self-dep pruned

    def test_planning_failure_degrades_to_single(self, db, monkeypatch):
        import agents.decomposer.agent as dc

        def _boom(*a, **k):
            raise RuntimeError("llm down")

        monkeypatch.setattr(dc, "call_llm", _boom)
        db.create_task("t", "do the thing")
        result = dc.DecomposerAgent(db).run({"task_id": "t", "description": "do the thing"})
        assert result.spawned_task_ids == ["t__1"]
        assert any("planning failed" in w for w in result.warnings)


# --------------------------------------------------------------------------- router gate
class TestRouterGate:
    def test_absent_when_disabled(self):
        import orchestrator.router as r
        assert "decompose" not in r.PIPELINE_TEMPLATES
        # keyword_router must not KeyError on multi-part text when disabled
        assert r.keyword_router("break this into subtasks").pipeline_type != "decompose"

    def test_present_and_depth_gated_when_enabled(self, monkeypatch):
        monkeypatch.setenv("DECOMPOSITION_ENABLED", "true")
        import config, orchestrator.router as r
        try:
            importlib.reload(config)
            importlib.reload(r)
            assert "decompose" in r.PIPELINE_TEMPLATES
            assert r.keyword_router("split this into subtasks across services").pipeline_type == "decompose"
            gated = r._gate_decompose(r.PIPELINE_TEMPLATES["decompose"],
                                      {"metadata_json": {"depth": 2}})
            assert gated.pipeline_type == "full_sdlc"
        finally:
            # Restore to the documented default explicitly. delenv would let the
            # reload below re-read .env (which sets it "true"), re-polluting the
            # shared router module for later tests.
            monkeypatch.setenv("DECOMPOSITION_ENABLED", "false")
            importlib.reload(config)
            importlib.reload(r)
