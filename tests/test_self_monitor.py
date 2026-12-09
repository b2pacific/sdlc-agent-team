"""Tests for the SelfMonitorAgent + its new DB helpers (real temp DB)."""
from __future__ import annotations

import os

import pytest


@pytest.fixture
def db(tmp_path):
    os.environ["DB_PATH"] = str(tmp_path / "test.db")
    from db.schema import init_db
    from db.manager import DatabaseManager
    init_db(str(tmp_path / "test.db"))
    return DatabaseManager(str(tmp_path / "test.db"))


def _seed(db, task_id, status):
    db.create_task(task_id=task_id, description=f"desc {task_id}")
    db.update_task_status(task_id, status)


def _agent(db):
    from agents.self_monitor.agent import SelfMonitorAgent
    return SelfMonitorAgent(db)


class TestDbHelpers:
    def test_ensure_system_monitor_idempotent(self, db):
        db.ensure_system_monitor()
        db.ensure_system_monitor()  # second call must not raise / duplicate
        from config import SELF_MONITOR_ID
        assert db.get_monitor(SELF_MONITOR_ID) is not None
        # reserved row is disabled so the external monitor sweep skips it
        assert db.get_monitor(SELF_MONITOR_ID)["enabled"] == 0

    def test_recent_terminal_tasks_excludes_in_progress(self, db):
        _seed(db, "done1", "completed")
        _seed(db, "run1", "building")   # in-progress — excluded
        _seed(db, "fail1", "failed")
        rows = db.get_recent_terminal_tasks(10)
        ids = {r["task_id"] for r in rows}
        assert ids == {"done1", "fail1"}

    def test_has_open_self_alert_dedupe(self, db):
        db.ensure_system_monitor()
        assert db.has_open_self_alert("success_rate") is False
        from config import SELF_MONITOR_ID
        db.create_monitor_alert("a1", SELF_MONITOR_ID,
                                "[success_rate] rate low", "warning")
        assert db.has_open_self_alert("success_rate") is True
        assert db.has_open_self_alert("stuck_tasks") is False


class TestSuccessRateKpi:
    def test_no_alert_below_min_sample(self, db):
        # only 3 terminal tasks, all failed, but below SELF_MONITOR_MIN_SAMPLE
        for i in range(3):
            _seed(db, f"f{i}", "failed")
        result = _agent(db).run()
        kinds = [a.content for a in result.alerts]
        assert not any("[success_rate]" in c for c in kinds)

    def test_fires_when_success_rate_low(self, db):
        for i in range(6):
            _seed(db, f"f{i}", "failed")
        for i in range(2):
            _seed(db, f"ok{i}", "completed")   # 2/8 = 25% < 60%
        result = _agent(db).run()
        assert any(a.content.startswith("[success_rate]") for a in result.alerts)
        assert any(a.severity == "warning" for a in result.alerts)

    def test_no_alert_when_healthy(self, db):
        for i in range(8):
            _seed(db, f"ok{i}", "completed")
        result = _agent(db).run()
        assert not any(a.content.startswith("[success_rate]") for a in result.alerts)

    def test_second_run_does_not_refire(self, db):
        for i in range(8):
            _seed(db, f"f{i}", "failed")
        first = _agent(db).run()
        assert any(a.content.startswith("[success_rate]") for a in first.alerts)
        second = _agent(db).run()  # alert still unseen → deduped
        assert not any(a.content.startswith("[success_rate]") for a in second.alerts)


class TestEscalationBacklogKpi:
    def test_fires_on_needs_input_backlog(self, db):
        for i in range(3):
            _seed(db, f"ni{i}", "needs_input")
        result = _agent(db).run()
        assert any(a.content.startswith("[escalation_backlog]") for a in result.alerts)

    def test_empty_history_no_crash(self, db):
        result = _agent(db).run()  # no tasks at all
        assert result.alerts_fired == 0
