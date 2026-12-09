"""Tests for safe_relative_path() helper."""
from __future__ import annotations

import pytest
from utils.workspace import safe_relative_path


# ---------------------------------------------------------------------------
# safe_relative_path unit tests
# ---------------------------------------------------------------------------

class TestSafeRelativePath:
    # --- Accepted forms ---

    @pytest.mark.parametrize("path", [
        "src/app.py",
        "requirements.txt",
        "Makefile",
        "nested/deep/file.json",
        "my-service/src/main.go",
        "app/views/index.html",
    ])
    def test_accepts_ordinary_relative_paths(self, path):
        assert safe_relative_path(path) is True

    # --- Rejected: absolute POSIX paths ---

    @pytest.mark.parametrize("path", [
        "/etc/hosts",
        "/etc/passwd",
        "/usr/bin/python",
        "/home/user/.bashrc",
    ])
    def test_rejects_absolute_posix(self, path):
        assert safe_relative_path(path) is False

    # --- Rejected: tilde paths ---

    def test_rejects_tilde_home(self):
        assert safe_relative_path("~/secret") is False

    def test_rejects_tilde_prefix(self):
        assert safe_relative_path("~root/.ssh/authorized_keys") is False

    # --- Rejected: Windows drive letters ---

    def test_rejects_windows_drive_backslash(self):
        assert safe_relative_path("C:\\Windows\\System32\\evil.dll") is False

    def test_rejects_windows_drive_forward_slash(self):
        assert safe_relative_path("C:/Users/attacker/payload.exe") is False

    # --- Rejected: .. escapes ---

    @pytest.mark.parametrize("path", [
        "../etc/passwd",
        "../../root/.ssh/id_rsa",
        "safe/../../../etc/hosts",
        "a/b/../../../../../../tmp/evil",
    ])
    def test_rejects_dotdot_escape(self, path):
        assert safe_relative_path(path) is False

    # --- Edge cases ---

    def test_rejects_empty_string(self):
        assert safe_relative_path("") is False

    def test_rejects_none(self):
        assert safe_relative_path(None) is False  # type: ignore[arg-type]

    def test_accepts_dotdot_inside_valid_path(self):
        # A path like "src/components/../utils/helper.py" resolves to
        # "src/utils/helper.py" which is still inside the workspace.
        assert safe_relative_path("src/components/../utils/helper.py") is True
