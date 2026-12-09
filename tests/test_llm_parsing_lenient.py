"""Tests for utils.llm_parsing.parse_llm_json_lenient."""
from __future__ import annotations

from utils.llm_parsing import parse_llm_json_lenient


class TestLenientCleanInputs:
    def test_clean_json_not_truncated(self):
        parsed, truncated = parse_llm_json_lenient(
            '{"success": true, "summary": "ok"}', source="coding"
        )
        assert truncated is False
        assert parsed == {"success": True, "summary": "ok"}

    def test_fenced_clean_json(self):
        parsed, truncated = parse_llm_json_lenient(
            '```json\n{"success": false, "summary": "nope"}\n```',
            source="coding",
        )
        assert truncated is False
        assert parsed["success"] is False
        assert parsed["summary"] == "nope"

    def test_prose_prefix_stripped(self):
        parsed, truncated = parse_llm_json_lenient(
            'Done!\n{"success": true, "summary": "x"}',
            source="coding",
        )
        # The first { is not at index 0, so we strip prose and parse cleanly.
        assert truncated is False
        assert parsed["success"] is True


class TestLenientTruncatedInputs:
    def test_missing_trailing_brace(self):
        parsed, truncated = parse_llm_json_lenient(
            '{"success": true, "summary": "ok"',
            source="coding",
        )
        assert truncated is True
        assert parsed.get("success") is True
        assert parsed.get("summary") == "ok"

    def test_truncated_mid_string(self):
        # Real-world incident: the response ended mid-summary.
        partial = (
            '{ "success": true, "summary": "Produced a consolidated DRIP OAuth2 '
            'gap analysis covering both auth-service and consent-bff, with per-service '
            'change lists, cross-service contracts, revisions to the'
        )
        parsed, truncated = parse_llm_json_lenient(partial, source="coding")
        assert truncated is True
        # Both auto-close path or regex path should recover both fields.
        assert parsed.get("success") is True
        assert "consolidated DRIP" in parsed.get("summary", "")

    def test_truncated_mid_key_recovers_success(self):
        # Truncation before summary even started — still recover success.
        partial = '{"success": true, "comple'
        parsed, truncated = parse_llm_json_lenient(partial, source="coding")
        assert truncated is True
        assert parsed.get("success") is True

    def test_empty_content_returns_empty_dict_truncated(self):
        parsed, truncated = parse_llm_json_lenient("", source="coding")
        assert truncated is True
        assert parsed == {}

    def test_none_content(self):
        parsed, truncated = parse_llm_json_lenient(None, source="coding")
        assert truncated is True
        assert parsed == {}

    def test_garbage_returns_truncated_empty(self):
        parsed, truncated = parse_llm_json_lenient(
            "I am just prose with no JSON here.", source="coding"
        )
        assert truncated is True
        # No recoverable fields → empty dict.
        assert parsed == {}

    def test_recovers_success_false(self):
        partial = '{"success": false, "summary": "failed because of x", "error":'
        parsed, truncated = parse_llm_json_lenient(partial, source="coding")
        assert truncated is True
        assert parsed.get("success") is False
        assert "failed because" in parsed.get("summary", "")

    def test_never_raises(self):
        # Sanity: lots of malformed inputs, none should raise.
        for bad in (
            "", "{", "}", "{{",
            '{"a":', '{"success":', '{"success": tru',
            "invalid",
            "completely broken  input",
        ):
            parsed, truncated = parse_llm_json_lenient(bad, source="coding")
            assert isinstance(parsed, dict)
            assert isinstance(truncated, bool)


class TestLenientPreservesEscapes:
    def test_escaped_quote_in_summary(self):
        parsed, truncated = parse_llm_json_lenient(
            '{"success": true, "summary": "he said \\"hi\\""}',
            source="coding",
        )
        assert truncated is False
        assert 'he said "hi"' in parsed["summary"]
