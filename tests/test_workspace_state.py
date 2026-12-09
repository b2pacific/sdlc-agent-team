"""Tests for utils.workspace_state.inspect_workspace_state."""
from __future__ import annotations

import os
import subprocess

import pytest

from utils.workspace_state import (
    WorkspaceState,
    inspect_workspace_state,
)


class TestWorkspaceStateBasic:
    def test_missing_directory(self):
        state = inspect_workspace_state("/nonexistent/path/here")
        assert state.files_present == 0
        assert state.has_changes is False

    def test_empty_directory(self, tmp_path):
        state = inspect_workspace_state(str(tmp_path))
        assert state.files_present == 0
        assert state.bytes_written == 0
        assert state.has_git is False
        assert state.has_changes is False

    def test_single_file_present(self, tmp_path):
        (tmp_path / "hello.py").write_text("print('hi')")
        state = inspect_workspace_state(str(tmp_path))
        assert state.files_present == 1
        assert state.bytes_written == len("print('hi')")
        assert state.files_added_or_modified == 1
        assert state.has_changes is True

    def test_skips_hidden_and_cache_dirs(self, tmp_path):
        (tmp_path / "real.py").write_text("x")
        cache = tmp_path / "__pycache__"
        cache.mkdir()
        (cache / "fake.pyc").write_text("noise")
        hidden = tmp_path / ".secret"
        hidden.mkdir()
        (hidden / "x").write_text("noise")
        (tmp_path / ".dotfile").write_text("noise")
        state = inspect_workspace_state(str(tmp_path))
        assert state.files_present == 1

    def test_extra_paths_touched_propagates(self, tmp_path):
        state = inspect_workspace_state(
            str(tmp_path), extra_paths_touched=["/tmp/a.md", "/Users/foo/b.md"]
        )
        assert state.extra_paths_touched == ["/tmp/a.md", "/Users/foo/b.md"]
        assert state.has_changes is True  # extra paths count as evidence


class TestWorkspaceStateGit:
    """Verify the git-diff path works when a real repo exists."""

    def _init_repo(self, path):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        subprocess.run(["git", "init", "-q"], cwd=path, check=True, env=env)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=path, check=True, env=env)
        subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True, env=env)
        (path / "base.txt").write_text("baseline")
        subprocess.run(["git", "add", "."], cwd=path, check=True, env=env)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True, env=env)
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=path, check=True,
            capture_output=True, text=True, env=env,
        ).stdout.strip()
        return sha, env

    def test_git_no_diff(self, tmp_path):
        try:
            sha, _ = self._init_repo(tmp_path)
        except (subprocess.CalledProcessError, FileNotFoundError):
            pytest.skip("git not available")
        state = inspect_workspace_state(str(tmp_path), original_commit=sha)
        assert state.has_git is True
        assert state.commits_made == 0
        # No diff vs baseline → files_added_or_modified is 0 (baseline file is present though).
        assert state.files_added_or_modified == 0
        assert state.files_present == 1

    def test_git_with_untracked_change(self, tmp_path):
        try:
            sha, _ = self._init_repo(tmp_path)
        except (subprocess.CalledProcessError, FileNotFoundError):
            pytest.skip("git not available")
        (tmp_path / "new.txt").write_text("added by agent")
        state = inspect_workspace_state(str(tmp_path), original_commit=sha)
        assert state.has_git is True
        # status --porcelain catches the untracked file.
        assert state.files_added_or_modified >= 1
        assert state.has_changes is True


class TestHasChanges:
    def test_no_changes_property(self):
        state = WorkspaceState()
        assert state.has_changes is False

    def test_files_present_counts(self):
        state = WorkspaceState(files_present=3)
        assert state.has_changes is True

    def test_extra_paths_count(self):
        state = WorkspaceState(extra_paths_touched=["/p"])
        assert state.has_changes is True

    def test_commits_count(self):
        state = WorkspaceState(commits_made=1)
        assert state.has_changes is True
