"""Tests for F0.1 — terminal status coverage.

Validates that:
1. TERMINAL_STATUSES in orchestrator/router.py is computed from PIPELINE_TEMPLATES,
   so no template's terminal_status can silently be absent from the set.
2. deps_satisfied() unblocks dependents for every success status a template declares,
   and never for a failed/cancelled dependency.
"""
from __future__ import annotations

import pytest
from orchestrator.router import PIPELINE_TEMPLATES, TERMINAL_STATUSES, SUCCESS_TERMINAL_STATUSES


class TestTerminalStatusCoverage:
    def test_every_template_terminal_status_in_set(self):
        """Every PipelineDefinition.terminal_status must be in TERMINAL_STATUSES."""
        for name, template in PIPELINE_TEMPLATES.items():
            assert template.terminal_status in TERMINAL_STATUSES, (
                f"Pipeline '{name}' has terminal_status={template.terminal_status!r} "
                f"which is absent from TERMINAL_STATUSES={TERMINAL_STATUSES}. "
                f"Add it to the router's TERMINAL_STATUSES computation."
            )

    def test_failure_statuses_included(self):
        assert "failed" in TERMINAL_STATUSES
        assert "qa_exhausted" in TERMINAL_STATUSES

    def test_qa_passed_included(self):
        assert "qa_passed" in TERMINAL_STATUSES

    def test_completed_included(self):
        assert "completed" in TERMINAL_STATUSES

    def test_pending_not_terminal(self):
        assert "pending" not in TERMINAL_STATUSES

    def test_building_not_terminal(self):
        assert "building" not in TERMINAL_STATUSES

    @pytest.mark.parametrize("template_name,template", list(PIPELINE_TEMPLATES.items()))
    def test_parametrised_per_template(self, template_name, template):
        assert template.terminal_status in TERMINAL_STATUSES


class TestDepsSatisfied:
    """Integration tests for deps_satisfied() with all terminal statuses."""

    @pytest.fixture
    def db(self, tmp_path):
        import os
        os.environ["DB_PATH"] = str(tmp_path / "test.db")
        from db.schema import init_db
        from db.manager import DatabaseManager
        init_db(str(tmp_path / "test.db"))
        mgr = DatabaseManager(str(tmp_path / "test.db"))
        yield mgr

    def _create_task(self, db, task_id, status="pending"):
        db._execute(
            "INSERT INTO tasks (task_id, description, status) VALUES (?, ?, ?)",
            (task_id, "test task", status),
        )
        db._commit()

    def _set_status(self, db, task_id, status):
        db._execute(
            "UPDATE tasks SET status = ? WHERE task_id = ?", (status, task_id)
        )
        db._commit()

    def _add_dep(self, db, task_id, depends_on):
        db._execute(
            "INSERT INTO task_deps (task_id, depends_on) VALUES (?, ?)",
            (task_id, depends_on),
        )
        db._commit()

    def test_deps_satisfied_when_dep_completed(self, db):
        self._create_task(db, "A", status="completed")
        self._create_task(db, "B", status="pending")
        self._add_dep(db, "B", "A")
        assert db.deps_satisfied("B") is True

    def test_deps_satisfied_when_dep_qa_passed(self, db):
        self._create_task(db, "A", status="qa_passed")
        self._create_task(db, "B", status="pending")
        self._add_dep(db, "B", "A")
        assert db.deps_satisfied("B") is True

    @pytest.mark.parametrize("failure_status", ["failed", "qa_exhausted", "cancelled"])
    def test_failed_dep_does_not_satisfy_but_is_reported(self, db, failure_status):
        """A failed/cancelled dependency must not unblock its dependent (which
        would build on broken work); it is surfaced so the orchestrator can fail
        the dependent instead of leaving it pending forever."""
        self._create_task(db, "A", status=failure_status)
        self._create_task(db, "B", status="pending")
        self._add_dep(db, "B", "A")
        assert db.deps_satisfied("B") is False
        assert db.get_failed_dependencies("B") == [{"task_id": "A", "status": failure_status}]

    def test_successful_dep_is_not_reported_as_failed(self, db):
        self._create_task(db, "A", status="qa_passed")
        self._create_task(db, "B", status="pending")
        self._add_dep(db, "B", "A")
        assert db.get_failed_dependencies("B") == []

    def test_deps_not_satisfied_when_dep_pending(self, db):
        self._create_task(db, "A", status="pending")
        self._create_task(db, "B", status="pending")
        self._add_dep(db, "B", "A")
        assert db.deps_satisfied("B") is False

    def test_deps_not_satisfied_when_dep_building(self, db):
        self._create_task(db, "A", status="building")
        self._create_task(db, "B", status="pending")
        self._add_dep(db, "B", "A")
        assert db.deps_satisfied("B") is False

    def test_deps_satisfied_with_no_deps(self, db):
        self._create_task(db, "solo", status="pending")
        assert db.deps_satisfied("solo") is True

    @pytest.mark.parametrize("terminal_status", sorted(SUCCESS_TERMINAL_STATUSES))
    def test_deps_satisfied_for_all_success_statuses(self, db, terminal_status):
        """Parametrised: every success terminal status must unblock a dependent."""
        a_id = f"A_{terminal_status}"
        b_id = f"B_{terminal_status}"
        self._create_task(db, a_id, status=terminal_status)
        self._create_task(db, b_id, status="pending")
        self._add_dep(db, b_id, a_id)
        assert db.deps_satisfied(b_id) is True, (
            f"deps_satisfied returned False when dependency status={terminal_status!r}"
        )
