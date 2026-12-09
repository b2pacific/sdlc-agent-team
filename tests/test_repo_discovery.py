"""Workstream C — local/GitHub repo discovery + write allowlist.

Covers: locate_repo (exact/partial match, own-tree exclusion, capped scan),
clone_if_missing (local hit short-circuit, cache hit, org resolution, URL/path
rejection, clone invocation), capability wiring, and the write_local_file
path allowlist guard.
"""
from __future__ import annotations

import os

import pytest


@pytest.fixture
def runner():
    from utils.tool_runner import ToolRunner
    return ToolRunner()


def _make_repo(root, name):
    d = os.path.join(root, name)
    os.makedirs(os.path.join(d, ".git"), exist_ok=True)
    return d


# --------------------------------------------------------------------------- wiring
class TestWiring:
    def test_group_and_capability(self):
        from utils.tool_groups import TOOL_GROUPS, CAPABILITY_TOOL_MAP
        assert TOOL_GROUPS["repo_discovery"] == ["locate_repo", "clone_if_missing"]
        assert CAPABILITY_TOOL_MAP["repo_discovery"] == ["repo_discovery"]

    def test_granted_agents_inherit_tools(self):
        from utils.capabilities import CAPABILITY_MATRIX
        for agent in ("pm", "research_investigator", "evidence_collector"):
            tools = CAPABILITY_MATRIX[agent].tools()
            assert "locate_repo" in tools and "clone_if_missing" in tools


# --------------------------------------------------------------------------- locate_repo
class TestLocateRepo:
    def test_exact_match_beats_partial(self, runner, tmp_path, monkeypatch):
        import config
        root = str(tmp_path / "dev")
        _make_repo(root, "device-service")
        _make_repo(root, "device-service-client")  # partial
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.realpath(root)])

        out = runner.execute("locate_repo", {"name": "device-service"})
        assert out["match_kind"] == "exact"
        assert [os.path.basename(p) for p in out["matches"]] == ["device-service"]

    def test_partial_when_no_exact(self, runner, tmp_path, monkeypatch):
        import config
        root = str(tmp_path / "dev")
        _make_repo(root, "otp-service-go")
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.realpath(root)])

        out = runner.execute("locate_repo", {"name": "otp-service"})
        assert out["match_kind"] == "partial"
        assert out["count"] == 1

    def test_owner_slash_name_matches_leaf(self, runner, tmp_path, monkeypatch):
        import config
        root = str(tmp_path / "dev")
        _make_repo(root, "device-service")
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.realpath(root)])

        out = runner.execute("locate_repo", {"name": "acme/device-service"})
        assert out["count"] == 1

    def test_no_match(self, runner, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.realpath(str(tmp_path))])
        out = runner.execute("locate_repo", {"name": "nonexistent"})
        assert out["matches"] == [] and out["match_kind"] == "none"

    def test_excludes_agents_own_tree(self, runner, tmp_path, monkeypatch):
        import config
        # A repo whose name matches BASE_DIR's basename must not be surfaced when
        # it IS the agents' own tree.
        base = os.path.realpath(config.BASE_DIR)
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.dirname(base)])
        leaf = os.path.basename(base)
        out = runner.execute("locate_repo", {"name": leaf})
        assert base not in [os.path.realpath(p) for p in out["matches"]]


# --------------------------------------------------------------------------- clone_if_missing
class TestCloneIfMissing:
    def test_local_hit_short_circuits(self, runner, tmp_path, monkeypatch):
        import config
        root = str(tmp_path / "dev")
        repo = _make_repo(root, "device-service")
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.realpath(root)])

        out = runner.execute("clone_if_missing", {"name": "device-service"})
        assert out["cloned"] is False and out["source"] == "local"
        assert os.path.realpath(out["path"]) == os.path.realpath(repo)

    def test_rejects_url_and_path(self, runner):
        for bad in ("https://github.com/x/y", "git@github.com:x/y.git",
                    "/Users/me/code/x", "~/code/x"):
            out = runner.execute("clone_if_missing", {"name": bad})
            assert "error" in out

    def test_cache_hit(self, runner, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.realpath(str(tmp_path / "empty"))])
        cache = str(tmp_path / "cache")
        monkeypatch.setattr(config, "REPO_CACHE_DIR", os.path.realpath(cache))
        _make_repo(cache, "widget")  # pre-existing clone in cache

        out = runner.execute("clone_if_missing", {"name": "acme/widget"})
        assert out["cloned"] is False and out["source"] == "cache"

    def test_clones_when_absent(self, runner, tmp_path, monkeypatch):
        import config
        import utils.tool_runner as tr
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.realpath(str(tmp_path / "empty"))])
        cache = os.path.realpath(str(tmp_path / "cache"))
        monkeypatch.setattr(config, "REPO_CACHE_DIR", cache)

        calls = {}

        class _FakeClient:
            def resolve_repo(self, repo):
                return repo if "/" in repo else f"acme/{repo}"

            def clone_repo(self, repo, dest, depth=1):
                calls["repo"] = repo
                calls["dest"] = dest
                os.makedirs(os.path.join(dest, ".git"), exist_ok=True)
                return dest

        monkeypatch.setattr(tr, "get_github_client", lambda: _FakeClient())
        out = runner.execute("clone_if_missing", {"name": "new-service"})
        assert out["cloned"] is True and out["source"] == "github"
        assert calls["repo"] == "acme/new-service"
        assert os.path.basename(calls["dest"]) == "new-service"

    def test_unresolvable_without_org(self, runner, tmp_path, monkeypatch):
        import config
        import utils.tool_runner as tr
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.realpath(str(tmp_path / "empty"))])

        class _NoOrgClient:
            def resolve_repo(self, repo):
                return repo  # no org configured, no slash added

        monkeypatch.setattr(tr, "get_github_client", lambda: _NoOrgClient())
        out = runner.execute("clone_if_missing", {"name": "loose-name"})
        assert "error" in out and "owner/name" in out["error"]


# --------------------------------------------------------------------------- write allowlist
class TestWriteAllowlist:
    def test_allows_dev_root(self, runner, tmp_path, monkeypatch):
        import config
        root = os.path.realpath(str(tmp_path / "dev"))
        os.makedirs(root, exist_ok=True)
        monkeypatch.setattr(config, "DEV_ROOTS", [root])
        target = os.path.join(root, "sub", "report.md")
        out = runner.execute("write_local_file", {"path": target, "content": "ok"})
        assert out.get("written") == target

    def test_blocks_outside_roots(self, runner, tmp_path, monkeypatch):
        import config
        monkeypatch.setattr(config, "DEV_ROOTS", [os.path.realpath(str(tmp_path / "dev"))])
        monkeypatch.setattr(config, "LOCAL_WRITE_EXTRA_ROOTS", [])
        # A home-dotfile-style path must be refused.
        target = os.path.join(os.path.expanduser("~"), ".ssh", "evil_authorized_keys")
        out = runner.execute("write_local_file", {"path": target, "content": "x"})
        assert "error" in out and "outside the allowed write roots" in out["error"]

    def test_extra_root_opt_in(self, runner, tmp_path, monkeypatch):
        import config
        extra = os.path.realpath(str(tmp_path / "extra"))
        os.makedirs(extra, exist_ok=True)
        monkeypatch.setattr(config, "DEV_ROOTS", [])
        monkeypatch.setattr(config, "LOCAL_WRITE_EXTRA_ROOTS", [extra])
        target = os.path.join(extra, "out.txt")
        out = runner.execute("write_local_file", {"path": target, "content": "y"})
        assert out.get("written") == target
