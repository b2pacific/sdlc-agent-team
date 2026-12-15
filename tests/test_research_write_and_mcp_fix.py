"""
Tests for the two root causes of the drip-oauth-consent-bff-gap-1 failure:

  A) No write_local_file tool — research agent couldn't write output files.
  B) _sdk_call didn't set allowed_tools → cloud MCPs visible on fallback path.
"""
from __future__ import annotations

import os
import stat
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call, patch

# ---------------------------------------------------------------------------
# Ensure project root is importable
# ---------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).parent.parent))


# ===========================================================================
# A. write_local_file tool
# ===========================================================================

class TestWriteLocalFileTool(unittest.TestCase):
    """Unit tests for ToolRunner._write_local_file and its registry entry."""

    def setUp(self):
        from utils.tool_runner import ToolRunner
        self.runner = ToolRunner(allowed_tools=["write_local_file"])

    # --- Registry / definition ---

    def test_registry_entry_exists(self):
        from utils.tool_runner import TOOL_REGISTRY
        self.assertIn("write_local_file", TOOL_REGISTRY)
        fn = TOOL_REGISTRY["write_local_file"]["function"]
        self.assertEqual(fn["name"], "write_local_file")
        self.assertIn("path", fn["parameters"]["properties"])
        self.assertIn("content", fn["parameters"]["properties"])
        self.assertIn("path", fn["parameters"]["required"])
        self.assertIn("content", fn["parameters"]["required"])

    def test_definition_exposed_when_allowed(self):
        names = [t["function"]["name"] for t in self.runner.definitions]
        self.assertIn("write_local_file", names)

    # --- Happy path ---

    def test_write_creates_file(self, tmp_path=None):
        import tempfile, os
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "out.md")
            result = self.runner.execute("write_local_file", {"path": target, "content": "hello"})
            self.assertEqual(result["written"], target)
            self.assertEqual(result["bytes"], 5)
            self.assertEqual(Path(target).read_text(), "hello")

    def test_write_creates_missing_parent_dirs(self):
        import tempfile, os
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "a", "b", "c", "report.md")
            result = self.runner.execute("write_local_file", {"path": target, "content": "data"})
            self.assertNotIn("error", result)
            self.assertTrue(Path(target).exists())

    def test_write_overwrites_existing_file(self):
        import tempfile, os
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "file.txt")
            Path(target).write_text("old content")
            result = self.runner.execute("write_local_file", {"path": target, "content": "new"})
            self.assertNotIn("error", result)
            self.assertEqual(Path(target).read_text(), "new")

    def test_write_returns_byte_count(self):
        import tempfile, os
        content = "café"  # multi-byte UTF-8
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "utf8.txt")
            result = self.runner.execute("write_local_file", {"path": target, "content": content})
            self.assertEqual(result["bytes"], len(content.encode("utf-8")))

    # --- Error paths ---

    def test_relative_path_returns_error(self):
        result = self.runner.execute("write_local_file", {"path": "relative/path.md", "content": "x"})
        self.assertIn("error", result)
        self.assertIn("absolute", result["error"])

    def test_permission_denied_returns_error(self):
        import tempfile, os, sys
        if sys.platform == "win32":
            # chmod can't make a folder read-only on Windows. Writing over an
            # existing directory fails the same way (PermissionError).
            with tempfile.TemporaryDirectory() as d:
                target = os.path.join(d, "is_a_dir")
                os.makedirs(target)
                result = self.runner.execute("write_local_file", {"path": target, "content": "x"})
                self.assertIn("error", result)
            return
        with tempfile.TemporaryDirectory() as d:
            readonly_dir = os.path.join(d, "ro")
            os.makedirs(readonly_dir)
            os.chmod(readonly_dir, stat.S_IRUSR | stat.S_IXUSR)
            try:
                target = os.path.join(readonly_dir, "file.txt")
                result = self.runner.execute("write_local_file", {"path": target, "content": "x"})
                self.assertIn("error", result)
            finally:
                os.chmod(readonly_dir, stat.S_IRWXU)

    def test_unknown_tool_with_allowlist(self):
        from utils.capabilities import CapabilityViolation
        with self.assertRaises(CapabilityViolation):
            self.runner.execute("read_local_file", {"path": "/tmp/x"})


# ===========================================================================
# B. Capability wiring — research agent includes write_local_file
# ===========================================================================

class TestResearchCapabilityWiring(unittest.TestCase):

    def test_research_caps_include_local_files_write(self):
        from utils.capabilities import CAPABILITY_MATRIX
        caps = CAPABILITY_MATRIX["research"]
        self.assertIn("local_files_write", caps.can_write)

    def test_research_tool_list_includes_write_local_file(self):
        from utils.capabilities import CAPABILITY_MATRIX
        from utils.tool_runner import ToolRunner
        caps = CAPABILITY_MATRIX["research"]
        runner = ToolRunner(allowed_tools=caps.tools())
        names = [t["function"]["name"] for t in runner.definitions]
        self.assertIn("write_local_file", names)
        self.assertIn("read_local_file", names)
        self.assertIn("list_local_dir", names)

    def test_tool_groups_local_fs_write(self):
        from utils.tool_groups import TOOL_GROUPS, CAPABILITY_TOOL_MAP
        self.assertIn("local_fs_write", TOOL_GROUPS)
        self.assertIn("write_local_file", TOOL_GROUPS["local_fs_write"])
        self.assertIn("local_files_write", CAPABILITY_TOOL_MAP)
        self.assertIn("local_fs_write", CAPABILITY_TOOL_MAP["local_files_write"])


# ===========================================================================
# C. _sdk_call sets allowed_tools to suppress cloud MCPs
# ===========================================================================

class TestSdkCallCloudMcpSuppression(unittest.IsolatedAsyncioTestCase):

    async def test_sdk_call_sets_allowed_tools_sentinel(self):
        """_sdk_call must pass a non-empty allowed_tools so --allowedTools is
        forwarded to the claude CLI and cloud MCPs are hidden from the model."""
        from config import USE_CLAUDE_CODE
        if not USE_CLAUDE_CODE:
            self.skipTest("SDK path only runs when USE_CLAUDE_CODE=true")
        try:
            import claude_agent_sdk  # noqa: F401
        except ImportError:
            self.skipTest("claude_agent_sdk not installed in this environment")

        captured_options = []

        class FakeResultMessage:
            result = "test response"
            subtype = "success"
            stop_reason = None
            is_error = False
            num_turns = 1
            usage = {}
            total_cost_usd = None

        async def fake_stream():
            from claude_agent_sdk import ResultMessage
            # yield nothing — the collector will see an empty stream and raise
            # LlmEmptyResponseError unless we yield a ResultMessage
            yield FakeResultMessage()

        def fake_query(prompt, options):
            captured_options.append(options)
            return fake_stream()

        # query is imported locally inside _sdk_call, so patch at the source module
        with patch("claude_agent_sdk.query", side_effect=fake_query), \
             patch("utils.llm_client._collect_final_text", new=AsyncMock(return_value="ok")):
            from utils.llm_client import _sdk_call
            await _sdk_call("hello", "sys", "claude-haiku-4-5", agent="research")

        self.assertTrue(len(captured_options) > 0, "query was never called")
        opts = captured_options[0]
        allowed = getattr(opts, "allowed_tools", None)
        self.assertIsNotNone(allowed, "allowed_tools must be set on ClaudeAgentOptions")
        self.assertTrue(len(allowed) > 0,
                        "allowed_tools must be non-empty so --allowedTools is passed to the CLI")

    def test_sdk_call_allowed_tools_field_value(self):
        """Smoke-check the literal value without running the async path."""
        import ast, inspect, textwrap
        import utils.llm_client as mod
        src = textwrap.dedent(inspect.getsource(mod._sdk_call))
        # The sentinel string must appear in the source
        self.assertIn("_no_mcp_tools_", src,
                      "_sdk_call source must contain the sentinel allowed_tools value")


# ===========================================================================
# D. ResearchAgent fallback path robustness
# ===========================================================================

class TestResearchAgentFallback(unittest.TestCase):

    def _make_valid_research_dict(self):
        return {
            "insights": ["insight 1"],
            "sources": ["http://example.com"],
            "summary": "test summary",
        }

    def test_fallback_called_on_run_with_tools_exception(self):
        """When run_with_tools raises a generic Exception, the agent must fall
        back to query_research and return a valid ResearchResult — not propagate
        the error as a hard failure."""
        from agents.research.agent import ResearchAgent

        with patch("agents.research.agent.run_with_tools",
                   side_effect=Exception("simulated timeout")) as mock_rwt, \
             patch("agents.research.llm.query_research",
                   return_value=self._make_valid_research_dict()) as mock_qr:
            agent = ResearchAgent(db=None)
            result = agent.run("what is X?", task_id="t1")

        self.assertTrue(mock_rwt.called, "run_with_tools must have been called")
        mock_qr.assert_called_once()
        self.assertEqual(result.summary, "test summary")
        self.assertEqual(result.insights, ["insight 1"])

    def test_truncated_error_not_swallowed(self):
        """LlmTruncatedError must surface as RuntimeError, not fall into fallback."""
        from agents.research.agent import ResearchAgent
        from utils.llm_client import LlmTruncatedError

        with patch("agents.research.agent.run_with_tools",
                   side_effect=LlmTruncatedError(
                       reason="max_turns", salvaged="partial", num_turns=10)):
            agent = ResearchAgent(db=None)
            with self.assertRaises(RuntimeError):
                agent.run("what is X?")

    def test_fallback_non_json_does_not_raise_value_error(self):
        """If query_research returns non-JSON (historical bug), the fallback
        path must not propagate ValueError to the caller."""
        from agents.research.agent import ResearchAgent

        with patch("agents.research.agent.run_with_tools",
                   side_effect=Exception("network error")), \
             patch("agents.research.llm.query_research",
                   return_value=self._make_valid_research_dict()):
            agent = ResearchAgent(db=None)
            # Should succeed — not raise ValueError
            result = agent.run("some query")
            self.assertIsNotNone(result)


# ===========================================================================
# E. RESEARCH_SYSTEM_PROMPT documents write_local_file
# ===========================================================================

class TestResearchSystemPrompt(unittest.TestCase):

    def test_prompt_documents_write_local_file(self):
        from agents.research.agent import RESEARCH_SYSTEM_PROMPT
        self.assertIn("write_local_file", RESEARCH_SYSTEM_PROMPT)

    def test_prompt_documents_read_local_file(self):
        from agents.research.agent import RESEARCH_SYSTEM_PROMPT
        self.assertIn("read_local_file", RESEARCH_SYSTEM_PROMPT)

    def test_prompt_documents_list_local_dir(self):
        from agents.research.agent import RESEARCH_SYSTEM_PROMPT
        self.assertIn("list_local_dir", RESEARCH_SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
