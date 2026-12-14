"""Tests for F1.1 — configurable approval policy.

Validates:
1. auto_approve policy returns True immediately without blocking or creating a DB record.
2. notify policy returns True immediately and fires a notification.
3. require_human (default) falls through to the normal blocking path.
4. Policy fallback: when no row matches, default is require_human.
5. DB get_approval_policy lookup order (priority, pattern matching).
"""
from __future__ import annotations

import pathlib
from unittest import mock

import pytest

from db.schema import initialize_db
from db.manager import DatabaseManager
from utils.risk_checker import RiskViolation


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path) -> DatabaseManager:
    pathlib.Path(tmp_path).mkdir(parents=True, exist_ok=True)
    db_path = str(pathlib.Path(tmp_path) / "test.db")
    initialize_db(db_path)
    return DatabaseManager(db_path)


def _violation(command: str = "rm -rf /tmp/x") -> RiskViolation:
    return RiskViolation(description="dangerous command", rule_id=1, command=command)


def _make_task(db: DatabaseManager) -> str:
    task_id = "tpolicy"
    db._execute(
        "INSERT OR IGNORE INTO tasks (task_id, description) VALUES (?, ?)",
        (task_id, "test"),
    )
    db._commit()
    return task_id


# ---------------------------------------------------------------------------
# DB policy lookup tests
# ---------------------------------------------------------------------------

class TestGetApprovalPolicy:
    def test_returns_require_human_when_no_rows(self, tmp_path):
        db = _make_db(tmp_path)
        result = db.get_approval_policy("command", "builder", "rm -rf /x")
        assert result == "require_human"

    def test_wildcard_row_matches(self, tmp_path):
        db = _make_db(tmp_path)
        db.upsert_approval_policy(policy="auto_approve")  # all NULLs = wildcard
        result = db.get_approval_policy("command", "builder", "any command")
        assert result == "auto_approve"

    def test_action_type_filter(self, tmp_path):
        db = _make_db(tmp_path)
        db.upsert_approval_policy(action_type="git_push", policy="auto_approve")
        assert db.get_approval_policy("git_push", "builder", "git push") == "auto_approve"
        assert db.get_approval_policy("command", "builder", "rm -rf") == "require_human"

    def test_command_pattern_sql_like(self, tmp_path):
        db = _make_db(tmp_path)
        db.upsert_approval_policy(command_pattern="git push%", policy="notify")
        assert db.get_approval_policy("command", "builder", "git push origin main") == "notify"
        assert db.get_approval_policy("command", "builder", "rm -rf /x") == "require_human"

    def test_priority_selects_higher_row(self, tmp_path):
        db = _make_db(tmp_path)
        db.upsert_approval_policy(policy="require_human", priority=0)
        db.upsert_approval_policy(policy="auto_approve", priority=10)
        result = db.get_approval_policy("command", "builder", "any")
        assert result == "auto_approve"


# ---------------------------------------------------------------------------
# approval_gate.request_approval policy paths
# ---------------------------------------------------------------------------

class TestRequestApprovalPolicy:
    """Mock the DB policy and test the three code paths."""

    def _mock_db(self, policy: str, tmp_path):
        db = _make_db(tmp_path)
        _make_task(db)
        db.get_approval_policy = mock.Mock(return_value=policy)
        return db

    def test_auto_approve_returns_true_immediately(self, tmp_path):
        from utils.approval_gate import request_approval

        db = self._mock_db("auto_approve", tmp_path)
        v = _violation()

        with mock.patch("utils.approval_gate._push_approval_request") as mock_push, \
             mock.patch("utils.approval_gate._log_decision") as mock_log:
            result = request_approval("tpolicy", "builder", v, db)

        assert result is True
        mock_push.assert_not_called()
        mock_log.assert_called_once_with(db, "tpolicy", "builder", v, approved=True)

    def test_auto_approve_does_not_create_db_record(self, tmp_path):
        from utils.approval_gate import request_approval

        db = self._mock_db("auto_approve", tmp_path)
        v = _violation()

        with mock.patch("utils.approval_gate._log_decision"):
            request_approval("tpolicy", "builder", v, db)

        # No approval row should have been created
        pending = db.get_pending_approvals()
        assert pending == []

    def test_notify_returns_true_and_pushes(self, tmp_path):
        from utils.approval_gate import request_approval

        db = self._mock_db("notify", tmp_path)
        v = _violation("git push origin main")

        with mock.patch("utils.approval_gate._push_approval_request") as mock_push, \
             mock.patch("utils.approval_gate._notify_slack") as mock_notify, \
             mock.patch("utils.approval_gate._log_decision"):
            result = request_approval("tpolicy", "builder", v, db)

        assert result is True
        mock_push.assert_called_once()
        mock_notify.assert_called_once()

    def test_require_human_blocks_and_resolves(self, tmp_path):
        """simulate the full blocking path by resolving via a background thread."""
        import threading
        from utils.approval_gate import request_approval, resolve_approval

        db = self._mock_db("require_human", tmp_path)
        # restore the real create_approval so the DB path is exercised
        real_db = _make_db(tmp_path / "real")
        _make_task(real_db)

        v = _violation("rm -rf /some/preexisting")

        approved_ids = []

        def _capture_and_resolve(approval_id, *args, **kwargs):
            approved_ids.append(approval_id)
            # Resolve in a moment, after the event is registered
            def _resolve():
                import time; time.sleep(0.05)
                resolve_approval(approval_id, True)
            threading.Thread(target=_resolve, daemon=True).start()

        with mock.patch("utils.approval_gate._push_approval_request",
                        side_effect=_capture_and_resolve), \
             mock.patch("utils.approval_gate._approver_reachable", return_value=True), \
             mock.patch("utils.approval_gate._warn_if_no_clients"), \
             mock.patch("utils.approval_gate._log_decision"):
            result = request_approval("tpolicy", "builder", v, real_db)

        assert result is True

    def test_require_human_timeout_returns_false(self, tmp_path):
        from utils.approval_gate import request_approval

        db = self._mock_db("require_human", tmp_path)
        real_db = _make_db(tmp_path / "real2")
        _make_task(real_db)

        v = _violation("rm -rf /etc")

        with mock.patch.object(
            __import__("utils.approval_gate", fromlist=["approval_gate"]),
            "APPROVAL_TIMEOUT_SECONDS", new=0,
        ), mock.patch("utils.approval_gate.APPROVAL_TIMEOUT_SECONDS", 0), \
           mock.patch("utils.approval_gate._push_approval_request"), \
           mock.patch("utils.approval_gate._approver_reachable", return_value=True), \
           mock.patch("utils.approval_gate._warn_if_no_clients"), \
           mock.patch("utils.approval_gate._log_decision"):
            result = request_approval("tpolicy", "builder", v, real_db,
                                      action_type="command")

        assert result is False

    def test_no_reachable_approver_denies_immediately(self, tmp_path):
        """Headless runs must not freeze a stage for APPROVAL_TIMEOUT_SECONDS."""
        import time
        from utils.approval_gate import request_approval

        self._mock_db("require_human", tmp_path)
        real_db = _make_db(tmp_path / "real3")
        _make_task(real_db)
        v = _violation("gh pr create --fill")

        start = time.monotonic()
        with mock.patch("utils.approval_gate._approver_reachable", return_value=False), \
             mock.patch("utils.approval_gate.APPROVAL_TIMEOUT_SECONDS", 600), \
             mock.patch("utils.approval_gate._push_approval_request") as push, \
             mock.patch("utils.approval_gate._log_decision"):
            result = request_approval("tpolicy", "coding", v, real_db)

        assert result is False
        assert time.monotonic() - start < 2
        push.assert_not_called()
        statuses = [r["status"] for r in real_db._execute(
            "SELECT status FROM approvals").fetchall()]
        assert statuses == ["no_approver"]

    def test_fail_fast_can_be_disabled(self, tmp_path, monkeypatch):
        import config
        from utils.approval_gate import request_approval
        monkeypatch.setattr(config, "APPROVAL_FAIL_FAST_UNATTENDED", False)
        real_db = _make_db(tmp_path / "real4")
        _make_task(real_db)
        with mock.patch("utils.approval_gate._approver_reachable", return_value=False), \
             mock.patch("utils.approval_gate.APPROVAL_TIMEOUT_SECONDS", 0), \
             mock.patch("utils.approval_gate._push_approval_request") as push, \
             mock.patch("utils.approval_gate._warn_if_no_clients"), \
             mock.patch("utils.approval_gate._log_decision"):
            assert request_approval("tpolicy", "coding", _violation("gh pr create"), real_db) is False
        push.assert_called_once()  # took the waiting path


# ---------------------------------------------------------------------------
# ApprovalPolicy enum
# ---------------------------------------------------------------------------

class TestApprovalPolicyEnum:
    def test_valid_values(self):
        from utils.approval_gate import ApprovalPolicy
        assert ApprovalPolicy("auto_approve") == ApprovalPolicy.auto_approve
        assert ApprovalPolicy("require_human") == ApprovalPolicy.require_human
        assert ApprovalPolicy("notify") == ApprovalPolicy.notify

    def test_is_string(self):
        from utils.approval_gate import ApprovalPolicy
        assert ApprovalPolicy.auto_approve == "auto_approve"
