"""Workstream B — public web_search tool.

Covers: registry/dispatch wiring, capability-group inheritance, DuckDuckGo HTML
parsing (incl. /l/?uddg= redirect decoding and snippet pairing), max_results
cap, and graceful failure on empty query / network error / unparseable body.
"""
from __future__ import annotations

import io

import pytest


# A trimmed DuckDuckGo HTML result page: two results, one wrapped in the
# /l/?uddg= redirect, plus two snippets.
_DDG_HTML = """
<html><body>
<div class="result">
  <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs&amp;rut=abc">Example &amp; Docs</a>
  <a class="result__snippet" href="x">The <b>canonical</b> docs page.</a>
</div>
<div class="result">
  <a rel="nofollow" class="result__a" href="https://direct.example.org/page">Direct Result</a>
  <a class="result__snippet" href="y">A second snippet.</a>
</div>
</body></html>
"""


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False


@pytest.fixture
def runner():
    from utils.tool_runner import ToolRunner
    return ToolRunner()


def _patch_http(monkeypatch, body: str):
    import utils.tool_runner as tr

    def _fake_urlopen(req, timeout=10):
        return _FakeResp(body.encode())

    monkeypatch.setattr(tr.urllib.request, "urlopen", _fake_urlopen)


class TestWiring:
    def test_registered_and_in_web_read_group(self):
        from utils.tool_runner import TOOL_REGISTRY
        from utils.tool_groups import TOOL_GROUPS
        assert "web_search" in TOOL_REGISTRY
        assert "web_search" in TOOL_GROUPS["web_read"]

    def test_external_agents_inherit_it(self):
        from utils.capabilities import CAPABILITY_MATRIX
        # research holds `external` → web_read group → web_search
        assert "web_search" in CAPABILITY_MATRIX["research"].tools()
        assert "web_search" in CAPABILITY_MATRIX["evidence_collector"].tools()

    def test_dispatch_routes_to_impl(self, runner, monkeypatch):
        _patch_http(monkeypatch, _DDG_HTML)
        out = runner.execute("web_search", {"query": "canonical docs"})
        assert out["count"] == 2


class TestParsing:
    def test_decodes_redirect_and_direct_urls(self, runner, monkeypatch):
        _patch_http(monkeypatch, _DDG_HTML)
        out = runner.execute("web_search", {"query": "docs"})
        r = out["results"]
        assert r[0]["url"] == "https://example.com/docs"      # uddg-decoded
        assert r[0]["title"] == "Example & Docs"              # html-unescaped
        assert r[1]["url"] == "https://direct.example.org/page"

    def test_snippets_paired(self, runner, monkeypatch):
        _patch_http(monkeypatch, _DDG_HTML)
        out = runner.execute("web_search", {"query": "docs"})
        assert out["results"][0]["snippet"] == "The canonical docs page."

    def test_max_results_caps(self, runner, monkeypatch):
        _patch_http(monkeypatch, _DDG_HTML)
        out = runner.execute("web_search", {"query": "docs", "max_results": 1})
        assert out["count"] == 1


class TestGracefulFailure:
    def test_empty_query(self, runner):
        out = runner.execute("web_search", {"query": "   "})
        assert out["results"] == [] and "error" in out

    def test_network_error(self, runner, monkeypatch):
        import utils.tool_runner as tr

        def _boom(req, timeout=10):
            raise OSError("connection refused")

        monkeypatch.setattr(tr.urllib.request, "urlopen", _boom)
        out = runner.execute("web_search", {"query": "anything"})
        assert out["results"] == [] and "failed" in out["error"]

    def test_unparseable_body(self, runner, monkeypatch):
        _patch_http(monkeypatch, "<html><body>no results here</body></html>")
        out = runner.execute("web_search", {"query": "anything"})
        assert out["results"] == [] and "error" in out

    def test_unsupported_provider(self, runner, monkeypatch):
        import config
        monkeypatch.setattr(config, "WEB_SEARCH_PROVIDER", "bing")
        out = runner.execute("web_search", {"query": "x"})
        assert "unsupported" in out["error"]
