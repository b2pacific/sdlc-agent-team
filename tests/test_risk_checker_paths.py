"""Tests for F3.1 — Risk checker path normalisation.

Verifies that `rm` commands using absolute paths, ./relative paths, or bare
filenames all map to the same canonical key and correctly trigger or skip
approval based on whether the target file is pre-existing.
"""
from __future__ import annotations

import os
import pytest

from utils.risk_checker import RiskChecker
from utils.workspace import rel_path


# ---------------------------------------------------------------------------
# Unit tests: rel_path normalisation helper
# ---------------------------------------------------------------------------

class TestRelPath:
    """rel_path(workspace, path) must return a canonical relative path."""

    def test_bare_filename(self, tmp_path):
        assert rel_path(str(tmp_path), "file.py") == "file.py"

    def test_dotslash_prefix(self, tmp_path):
        assert rel_path(str(tmp_path), "./file.py") == "file.py"

    def test_absolute_inside_workspace(self, tmp_path):
        abs_path = str(tmp_path / "file.py")
        assert rel_path(str(tmp_path), abs_path) == "file.py"

    def test_nested_bare(self, tmp_path):
        assert rel_path(str(tmp_path), "src/app.py") == os.path.join("src", "app.py")

    def test_dotslash_nested(self, tmp_path):
        assert rel_path(str(tmp_path), "./src/app.py") == os.path.join("src", "app.py")

    def test_absolute_nested_inside_workspace(self, tmp_path):
        abs_path = str(tmp_path / "src" / "app.py")
        assert rel_path(str(tmp_path), abs_path) == os.path.join("src", "app.py")

    def test_all_three_forms_equal(self, tmp_path):
        bare = rel_path(str(tmp_path), "file.py")
        dotslash = rel_path(str(tmp_path), "./file.py")
        absolute = rel_path(str(tmp_path), str(tmp_path / "file.py"))
        assert bare == dotslash == absolute

    def test_nested_all_three_forms_equal(self, tmp_path):
        bare = rel_path(str(tmp_path), "src/app.py")
        dotslash = rel_path(str(tmp_path), "./src/app.py")
        absolute = rel_path(str(tmp_path), str(tmp_path / "src" / "app.py"))
        assert bare == dotslash == absolute

    def test_path_escaping_workspace_returned_as_is(self, tmp_path):
        """Paths that escape the workspace must be returned unchanged."""
        escaped = rel_path(str(tmp_path), "../../etc/passwd")
        assert escaped == "../../etc/passwd"

    def test_no_workspace_strips_dotslash(self):
        result = rel_path("", "./file.py")
        assert not result.startswith("./")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def db(tmp_path):
    os.environ["DB_PATH"] = str(tmp_path / "test.db")
    from db.schema import init_db
    from db.manager import DatabaseManager
    init_db(str(tmp_path / "test.db"))
    mgr = DatabaseManager(str(tmp_path / "test.db"))
    # Add a minimal rm rule so RiskChecker has something to match
    mgr.add_risk_rule(
        condition_type="command_pattern",
        pattern=r"\brm\b",
        description="file deletion",
    )
    yield mgr


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "workspace" / "task1"
    ws.mkdir(parents=True)
    return str(ws)


def _checker(db, workspace):
    return RiskChecker(db=db, task_id="task1", workspace=workspace)


# ---------------------------------------------------------------------------
# RiskChecker._extract_paths_from_rm normalisation
# ---------------------------------------------------------------------------

class TestExtractPathsNormalisation:
    """All three path forms for the same file must produce identical keys."""

    def test_bare_filename(self, workspace):
        rc = _checker(db=None, workspace=workspace)
        paths = rc._extract_paths_from_rm(f"rm file.py")
        assert paths == ["file.py"]

    def test_dotslash_prefix(self, workspace):
        rc = _checker(db=None, workspace=workspace)
        paths = rc._extract_paths_from_rm("rm ./file.py")
        assert paths == ["file.py"]

    def test_absolute_path(self, workspace):
        abs_path = os.path.join(workspace, "file.py")
        rc = _checker(db=None, workspace=workspace)
        paths = rc._extract_paths_from_rm(f"rm {abs_path}")
        assert paths == ["file.py"]

    def test_all_three_forms_produce_same_key(self, workspace):
        abs_path = os.path.join(workspace, "file.py")
        rc = _checker(db=None, workspace=workspace)
        bare = rc._extract_paths_from_rm("rm file.py")
        dotslash = rc._extract_paths_from_rm("rm ./file.py")
        absolute = rc._extract_paths_from_rm(f"rm {abs_path}")
        assert bare == dotslash == absolute

    def test_nested_all_three_forms_produce_same_key(self, workspace):
        abs_path = os.path.join(workspace, "src", "app.py")
        rc = _checker(db=None, workspace=workspace)
        bare = rc._extract_paths_from_rm("rm src/app.py")
        dotslash = rc._extract_paths_from_rm("rm ./src/app.py")
        absolute = rc._extract_paths_from_rm(f"rm {abs_path}")
        assert bare == dotslash == absolute

    def test_flags_skipped(self, workspace):
        rc = _checker(db=None, workspace=workspace)
        paths = rc._extract_paths_from_rm("rm -rf ./dir/file.py")
        assert paths == [os.path.join("dir", "file.py")]

    def test_multiple_paths(self, workspace):
        rc = _checker(db=None, workspace=workspace)
        paths = rc._extract_paths_from_rm("rm file.py ./other.py")
        assert len(paths) == 2
        assert "file.py" in paths
        assert "other.py" in paths


# ---------------------------------------------------------------------------
# check_command: approval triggered iff target is pre-existing
# ---------------------------------------------------------------------------

class TestRiskCheckerApprovalGating:
    """Approval is required for pre-existing files, skipped for agent-created."""

    def _setup_preexisting(self, db, workspace, relfile):
        """Mark *relfile* as pre-existing in the DB."""
        db.record_workspace_file("task1", relfile, created_by_agent=False)

    def _setup_agent_created(self, db, workspace, relfile):
        """Mark *relfile* as agent-created in the DB."""
        db.record_workspace_file("task1", relfile, created_by_agent=True)

    # --- bare filename ---

    def test_bare_preexisting_triggers_approval(self, db, workspace):
        self._setup_preexisting(db, workspace, "file.py")
        rc = _checker(db, workspace)
        assert rc.check_command("rm file.py") is not None

    def test_bare_agent_created_skips_approval(self, db, workspace):
        self._setup_agent_created(db, workspace, "file.py")
        rc = _checker(db, workspace)
        assert rc.check_command("rm file.py") is None

    # --- ./relative form ---

    def test_dotslash_preexisting_triggers_approval(self, db, workspace):
        self._setup_preexisting(db, workspace, "file.py")
        rc = _checker(db, workspace)
        assert rc.check_command("rm ./file.py") is not None

    def test_dotslash_agent_created_skips_approval(self, db, workspace):
        self._setup_agent_created(db, workspace, "file.py")
        rc = _checker(db, workspace)
        assert rc.check_command("rm ./file.py") is None

    # --- absolute path form ---

    def test_absolute_preexisting_triggers_approval(self, db, workspace):
        abs_path = os.path.join(workspace, "file.py")
        self._setup_preexisting(db, workspace, "file.py")
        rc = _checker(db, workspace)
        assert rc.check_command(f"rm {abs_path}") is not None

    def test_absolute_agent_created_skips_approval(self, db, workspace):
        abs_path = os.path.join(workspace, "file.py")
        self._setup_agent_created(db, workspace, "file.py")
        rc = _checker(db, workspace)
        assert rc.check_command(f"rm {abs_path}") is None

    # --- cross-form consistency: file registered as bare, command uses abs ---

    def test_registered_bare_triggered_by_absolute_command(self, db, workspace):
        """File registered as bare 'file.py', command uses absolute path."""
        self._setup_preexisting(db, workspace, "file.py")
        rc = _checker(db, workspace)
        abs_path = os.path.join(workspace, "file.py")
        assert rc.check_command(f"rm {abs_path}") is not None

    def test_registered_bare_triggered_by_dotslash_command(self, db, workspace):
        self._setup_preexisting(db, workspace, "file.py")
        rc = _checker(db, workspace)
        assert rc.check_command("rm ./file.py") is not None

    # --- target not in workspace_files at all → no approval (unknown = agent) ---

    def test_unknown_file_skips_approval(self, db, workspace):
        """A file not tracked in workspace_files is assumed agent-created."""
        rc = _checker(db, workspace)
        assert rc.check_command("rm untracked.py") is None

    # --- -rf on a directory that contains pre-existing files ---

    def test_rflag_with_preexisting_triggers_approval(self, db, workspace):
        self._setup_preexisting(db, workspace, "dir/file.py")
        rc = _checker(db, workspace)
        # rm -rf ./dir/file.py should normalise to dir/file.py
        assert rc.check_command("rm -rf ./dir/file.py") is not None

    # --- violation has correct metadata ---

    def test_violation_contains_command(self, db, workspace):
        self._setup_preexisting(db, workspace, "file.py")
        rc = _checker(db, workspace)
        violation = rc.check_command("rm file.py")
        assert violation is not None
        assert violation.command == "rm file.py"
        assert violation.rule_id is not None
