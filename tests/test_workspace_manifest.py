"""Tests for WorkspaceManifest — exact basename matching with root-first preference."""
from __future__ import annotations

import pytest
from utils.workspace_manifest import WorkspaceManifest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _find_output(*paths: str) -> str:
    """Simulate `find . -type f` output for the given relative paths."""
    return "\n".join(f"./{p}" for p in paths)


# ---------------------------------------------------------------------------
# Basic construction
# ---------------------------------------------------------------------------

class TestFromFindOutput:
    def test_empty_output_gives_empty_manifest(self):
        m = WorkspaceManifest.from_find_output("")
        assert m.paths == []
        assert m.by_basename == {}
        assert not m

    def test_single_file(self):
        m = WorkspaceManifest.from_find_output("./requirements.txt")
        assert "requirements.txt" in m.by_basename
        assert m.has("requirements.txt")

    def test_skips_ls_la_header_lines(self):
        output = (
            "total 42\n"
            "drwxr-xr-x  5 user group 160 Jan  1 00:00 .\n"
            "-rw-r--r--  1 user group  42 Jan  1 00:00 requirements.txt\n"
            "---\n"
            "./requirements.txt\n"
        )
        m = WorkspaceManifest.from_find_output(output)
        # Only the find-style line should register
        assert m.paths == ["requirements.txt"]

    def test_strip_prefix_removes_repo_directory(self):
        output = (
            "./my-repo/requirements.txt\n"
            "./my-repo/src/lib/requirements.txt\n"
        )
        m = WorkspaceManifest.from_find_output(output, strip_prefix="my-repo")
        # Both paths should be stored relative to the workspace (no leading "my-repo/")
        assert "requirements.txt" in m.by_basename
        paths = m.all_paths_for("requirements.txt")
        assert not any(p.startswith("my-repo") for p in paths)

    def test_paths_sorted_by_depth(self):
        output = (
            "./src/lib/requirements.txt\n"
            "./requirements.txt\n"
            "./a/b/c/requirements.txt\n"
        )
        m = WorkspaceManifest.from_find_output(output)
        paths = m.all_paths_for("requirements.txt")
        depths = [p.count("/") for p in paths]
        assert depths == sorted(depths), "Paths should be sorted shallowest first"


# ---------------------------------------------------------------------------
# Root-wins disambiguation
# ---------------------------------------------------------------------------

class TestPick:
    def test_root_wins_over_nested(self):
        """requirements.txt at root must be preferred over src/lib/requirements.txt."""
        output = (
            "./requirements.txt\n"
            "./src/lib/requirements.txt\n"
        )
        m = WorkspaceManifest.from_find_output(output)
        assert m.pick("requirements.txt") == "requirements.txt"

    def test_nested_wins_when_no_root(self):
        output = "./src/lib/requirements.txt\n"
        m = WorkspaceManifest.from_find_output(output)
        assert m.pick("requirements.txt") == "src/lib/requirements.txt"

    def test_missing_basename_returns_none(self):
        m = WorkspaceManifest.from_find_output("./setup.py\n")
        assert m.pick("requirements.txt") is None

    def test_has_returns_false_for_missing(self):
        m = WorkspaceManifest.from_find_output("./package.json\n")
        assert not m.has("requirements.txt")

    def test_has_returns_true_for_present(self):
        m = WorkspaceManifest.from_find_output("./requirements.txt\n")
        assert m.has("requirements.txt")


# ---------------------------------------------------------------------------
# No false positives (substring safety)
# ---------------------------------------------------------------------------

class TestNoFalsePositives:
    def test_dirname_containing_config_name_does_not_match(self):
        """A directory named 'requirements' should not match 'requirements.txt'."""
        output = "./requirements/base.txt\n"
        m = WorkspaceManifest.from_find_output(output)
        # basename is "base.txt" not "requirements.txt"
        assert not m.has("requirements.txt")

    def test_similar_name_does_not_match(self):
        output = "./requirements-dev.txt\n"
        m = WorkspaceManifest.from_find_output(output)
        assert not m.has("requirements.txt")
        assert m.has("requirements-dev.txt")

    def test_go_mod_not_matched_by_go_sum(self):
        output = "./go.sum\n"
        m = WorkspaceManifest.from_find_output(output)
        assert not m.has("go.mod")
        assert m.has("go.sum")


# ---------------------------------------------------------------------------
# all_paths_for
# ---------------------------------------------------------------------------

class TestAllPathsFor:
    def test_returns_all_occurrences_shallowest_first(self):
        output = (
            "./requirements.txt\n"
            "./a/requirements.txt\n"
            "./a/b/requirements.txt\n"
        )
        m = WorkspaceManifest.from_find_output(output)
        paths = m.all_paths_for("requirements.txt")
        assert paths[0] == "requirements.txt"
        assert len(paths) == 3

    def test_returns_empty_list_for_missing(self):
        m = WorkspaceManifest.from_find_output("./setup.py\n")
        assert m.all_paths_for("Makefile") == []


# ---------------------------------------------------------------------------
# len / bool
# ---------------------------------------------------------------------------

class TestDunderMethods:
    def test_len_counts_paths(self):
        output = "./a.py\n./b.py\n./c.py\n"
        m = WorkspaceManifest.from_find_output(output)
        assert len(m) == 3

    def test_bool_false_when_empty(self):
        assert not WorkspaceManifest()

    def test_bool_true_when_populated(self):
        assert WorkspaceManifest.from_find_output("./x.py\n")
