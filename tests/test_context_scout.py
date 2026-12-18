"""Workstream D — context_scout pre-flight stage.

Covers: registration + tier, bundle parsing (good/bad JSON), workspace_path
selection guards, run() setting workspace_path on a located repo, the
context_recall injection helper, and the flag-gated router prepend (on/off).
"""
from __future__ import annotations

import importlib
import json
import os

import pytest


def _git_repo(root, name):
    d = os.path.join(root, name)
    os.makedirs(os.path.join(d, ".git"), exist_ok=True)
    return d


# --------------------------------------------------------------------------- registration
class TestRegistration:
    def test_registered_with_bundle_output(self):
        from orchestrator.agent_registry import registry
        from utils.result_types import ContextBundle
        reg = registry.get("context_scout")
        assert reg is not None
        assert reg.output_type is ContextBundle
        assert reg.status_label == "scouting_context"

    def test_tier_and_status_wired(self):
        from utils.model_router import AGENT_TIERS
        from utils.task_status import IN_PROGRESS_STATUSES, TaskStatus
        assert AGENT_TIERS["context_scout"] == "smart"
        assert TaskStatus.SCOUTING_CONTEXT in IN_PROGRESS_STATUSES


# --------------------------------------------------------------------------- parsing
class TestParse:
    def test_parses_full_bundle(self):
        from agents.context_scout.agent import ContextScoutAgent
        raw = (
            '{"summary":"s","located_repos":[{"name":"svc","path":"/p","source":"local"}],'
            '"key_files":["/p/a.go"],"external_docs":["http://d"],'
            '"open_questions":["q"],"workspace_path":null}'
        )
        b = ContextScoutAgent()._parse(raw)
        assert b.summary == "s"
        assert b.located_repos[0].name == "svc"
        assert b.key_files == ["/p/a.go"]
        assert b.open_questions == ["q"]

    def test_invalid_json_degrades(self):
        from agents.context_scout.agent import ContextScoutAgent
        b = ContextScoutAgent()._parse("not json at all")
        assert b.warnings and "not valid JSON" in b.warnings[0]


# --------------------------------------------------------------------------- workspace choice
class TestChooseWorkspace:
    def test_single_git_repo_chosen(self, tmp_path):
        from agents.context_scout.agent import ContextScoutAgent
        from utils.result_types import ContextBundle, LocatedRepo
        repo = _git_repo(str(tmp_path), "svc")
        b = ContextBundle(located_repos=[LocatedRepo(name="svc", path=repo)])
        assert ContextScoutAgent()._choose_workspace(b) == os.path.realpath(repo)

    def test_non_git_rejected(self, tmp_path):
        from agents.context_scout.agent import ContextScoutAgent
        from utils.result_types import ContextBundle, LocatedRepo
        plain = str(tmp_path / "plain")
        os.makedirs(plain)
        b = ContextBundle(located_repos=[LocatedRepo(name="x", path=plain)])
        assert ContextScoutAgent()._choose_workspace(b) is None

    def test_ambiguous_two_repos_rejected(self, tmp_path):
        from agents.context_scout.agent import ContextScoutAgent
        from utils.result_types import ContextBundle, LocatedRepo
        r1 = _git_repo(str(tmp_path), "a")
        r2 = _git_repo(str(tmp_path), "b")
        b = ContextBundle(located_repos=[
            LocatedRepo(name="a", path=r1), LocatedRepo(name="b", path=r2)])
        assert ContextScoutAgent()._choose_workspace(b) is None

    def test_explicit_workspace_path_wins(self, tmp_path):
        from agents.context_scout.agent import ContextScoutAgent
        from utils.result_types import ContextBundle, LocatedRepo
        r1 = _git_repo(str(tmp_path), "a")
        r2 = _git_repo(str(tmp_path), "b")
        b = ContextBundle(
            workspace_path=r2,
            located_repos=[LocatedRepo(name="a", path=r1), LocatedRepo(name="b", path=r2)],
        )
        assert ContextScoutAgent()._choose_workspace(b) == os.path.realpath(r2)

    def test_own_tree_rejected(self):
        from agents.context_scout.agent import ContextScoutAgent
        from utils.result_types import ContextBundle, LocatedRepo
        import config
        b = ContextBundle(located_repos=[LocatedRepo(name="self", path=config.BASE_DIR)])
        assert ContextScoutAgent()._choose_workspace(b) is None


# --------------------------------------------------------------------------- run()
class TestRun:
    def test_sets_workspace_path_on_located_repo(self, tmp_path, monkeypatch):
        import agents.context_scout.agent as sc
        repo = _git_repo(str(tmp_path), "target-svc")
        raw = (
            '{"summary":"found it","located_repos":'
            f'[{{"name":"target-svc","path":{json.dumps(repo)},"source":"local"}}],'
            '"key_files":[],"external_docs":[],"open_questions":[],"workspace_path":null}'
        )
        monkeypatch.setattr(sc, "run_with_tools", lambda *a, **k: raw)

        writes = {}

        class _DB:
            def update_task_fields(self, task_id, **fields):
                writes.update(fields)

        task = {"task_id": "t1", "description": "fix target-svc"}
        bundle = sc.ContextScoutAgent(_DB()).run(task)
        assert bundle.workspace_path == os.path.realpath(repo)
        assert writes["workspace_path"] == os.path.realpath(repo)
        assert task["workspace_path"] == os.path.realpath(repo)  # visible this run

    def test_never_overwrites_explicit_workspace(self, tmp_path, monkeypatch):
        import agents.context_scout.agent as sc
        repo = _git_repo(str(tmp_path), "svc")
        raw = (f'{{"located_repos":[{{"name":"svc","path":{json.dumps(repo)}}}],'
               '"summary":"","key_files":[],"external_docs":[],"open_questions":[]}}')
        monkeypatch.setattr(sc, "run_with_tools", lambda *a, **k: raw)

        touched = {"called": False}

        class _DB:
            def update_task_fields(self, task_id, **fields):
                touched["called"] = True

        task = {"task_id": "t2", "description": "x", "workspace_path": "/preset/repo"}
        sc.ContextScoutAgent(_DB()).run(task)
        assert touched["called"] is False  # explicit path preserved

    def test_tool_failure_returns_empty_bundle(self, monkeypatch):
        import agents.context_scout.agent as sc
        from utils.result_types import ContextBundle

        def _boom(*a, **k):
            raise RuntimeError("loop exploded")

        monkeypatch.setattr(sc, "run_with_tools", _boom)
        b = sc.ContextScoutAgent(None).run({"task_id": "t3", "description": "x"})
        assert isinstance(b, ContextBundle)
        assert b.warnings and "scout failed" in b.warnings[0]


# --------------------------------------------------------------------------- injection
class TestContextRecall:
    def test_stash_and_format(self):
        from utils import context_recall
        from utils.result_types import ContextBundle, LocatedRepo
        task = {"task_id": "t"}
        bundle = ContextBundle(
            summary="the widget lives here",
            located_repos=[LocatedRepo(name="widget", path="/code/widget")],
            key_files=["/code/widget/main.go"],
            open_questions=["which env?"],
        )
        context_recall.stash(task, {"context_scout": bundle})
        block = context_recall.format_context_block(task)
        assert "the widget lives here" in block
        assert "/code/widget" in block
        assert "main.go" in block
        assert "which env?" in block

    def test_empty_when_no_bundle(self):
        from utils import context_recall
        assert context_recall.format_context_block({"task_id": "t"}) == ""
        # stash with no scout output is a no-op
        task = {"task_id": "t"}
        context_recall.stash(task, {})
        assert "context_bundle" not in task


# --------------------------------------------------------------------------- router flag
class TestRouterFlag:
    def test_disabled_by_default(self):
        import orchestrator.router as r
        assert r.PIPELINE_TEMPLATES["full_sdlc"].stages[0].agent == "pm"

    def test_enabled_prepends_and_validates(self, monkeypatch):
        monkeypatch.setenv("CONTEXT_SCOUT_ENABLED", "true")
        import config
        import orchestrator.router as r
        from orchestrator.pipeline_validator import validate_pipeline
        try:
            importlib.reload(config)
            importlib.reload(r)
            for name in ("full_sdlc", "build_and_test", "plan_and_build", "review_deep"):
                stages = r.PIPELINE_TEMPLATES[name].stages
                assert stages[0].agent == "context_scout"
                validate_pipeline(r.PIPELINE_TEMPLATES[name])  # must not raise
        finally:
            # Restore to the documented default explicitly. delenv would let the
            # reload below re-read .env (which sets it "true"), re-polluting the
            # shared router module for later tests.
            monkeypatch.setenv("CONTEXT_SCOUT_ENABLED", "false")
            importlib.reload(config)
            importlib.reload(r)
