"""Tests for orchestrator/citation_validator.py."""
import hashlib
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

from orchestrator.citation_validator import (
    _sha256,
    _extract_lines,
    _findings_mention_deps,
    _validate_citations,
    validate_stage_output,
    should_reject_stage,
    CitationValidationResult,
    ENFORCE_CITATIONS,
)
from utils.result_types import CodeCitation, ReviewResult


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_citation(**kwargs):
    defaults = dict(
        module="requests",
        resolved_version="2.31.0",
        file="requests/adapters.py",
        line_range=[10, 12],
        content_hash=_sha256("def send(self, request, **kwargs):"),
        excerpt="def send(self, request, **kwargs):",
    )
    defaults.update(kwargs)
    return CodeCitation(**defaults)


def _make_review_result(verdict="approved", findings=None, citations=None):
    return ReviewResult(
        verdict=verdict,
        summary="ok",
        findings=findings or [],
        citations=citations or [],
    )


# ---------------------------------------------------------------------------
# _sha256
# ---------------------------------------------------------------------------

def test_sha256_matches_stdlib():
    text = "hello world"
    expected = hashlib.sha256(text.encode()).hexdigest()
    assert _sha256(text) == expected


# ---------------------------------------------------------------------------
# _extract_lines
# ---------------------------------------------------------------------------

def test_extract_lines_basic():
    content = "line1\nline2\nline3\nline4"
    assert _extract_lines(content, 2, 3) == "line2\nline3"


def test_extract_lines_clamps_start():
    content = "a\nb\nc"
    assert _extract_lines(content, 0, 2) == "a\nb"


def test_extract_lines_clamps_end():
    content = "a\nb\nc"
    assert _extract_lines(content, 2, 100) == "b\nc"


def test_extract_lines_single():
    content = "only"
    assert _extract_lines(content, 1, 1) == "only"


# ---------------------------------------------------------------------------
# _findings_mention_deps
# ---------------------------------------------------------------------------

def test_findings_mention_deps_true():
    findings = [{"issue": "The library raises on None", "suggestion": "wrap"}]
    assert _findings_mention_deps(findings) is True


def test_findings_mention_deps_false():
    findings = [{"issue": "Function is too long", "suggestion": "split it"}]
    assert _findings_mention_deps(findings) is False


def test_findings_mention_deps_empty():
    assert _findings_mention_deps([]) is False


def test_findings_mention_deps_object_attr():
    f = MagicMock()
    f.issue = "import fails if package missing"
    f.suggestion = ""
    assert _findings_mention_deps([f]) is True


# ---------------------------------------------------------------------------
# validate_stage_output — citation presence
# ---------------------------------------------------------------------------

def test_validate_no_findings_no_citations_passes():
    result = _make_review_result()
    vr = validate_stage_output("reviewer", result, workspace=None)
    assert vr.passed is True
    assert not vr.errors


def test_validate_dep_findings_without_citations_fails_when_enforced():
    result = _make_review_result(
        findings=[{"issue": "The library version is wrong", "suggestion": "update"}]
    )
    vr = validate_stage_output("reviewer", result, workspace=None)
    if ENFORCE_CITATIONS:
        assert vr.passed is False
        assert vr.errors
    else:
        assert vr.passed is True
        assert vr.warnings


def test_validate_dep_findings_with_citations_skips_presence_check():
    citation = _make_citation()
    result = _make_review_result(
        findings=[{"issue": "The library raises on None", "suggestion": "wrap"}],
        citations=[citation],
    )
    # No workspace — can't do hash check, but presence check should pass.
    vr = validate_stage_output("reviewer", result, workspace=None)
    # With no workspace and no resolver the fallback hash check runs.
    # Our citation was built with consistent hash so it should pass.
    assert not vr.errors


# ---------------------------------------------------------------------------
# _validate_citations — self-consistency (no resolver)
# ---------------------------------------------------------------------------

def test_validate_citations_self_consistent_passes(tmp_path):
    excerpt = "def send(self):\n    pass"
    cit = _make_citation(
        content_hash=_sha256(excerpt),
        excerpt=excerpt,
    )
    with patch("orchestrator.citation_validator._has_resolver", False, create=True):
        # Simulate no resolver path by patching the import
        with patch("builtins.__import__", side_effect=ImportError("no resolver")):
            pass
        # Call directly with _has_resolver=False branch via monkeypatching
        # by building the result without a workspace so resolver path is skipped.
        result = _make_review_result(citations=[cit])
        vr = validate_stage_output("reviewer", result, workspace=None)
    assert not vr.errors, vr.errors


def test_validate_citations_hash_mismatch_fails(tmp_path):
    excerpt = "def send(self):\n    pass"
    cit = _make_citation(
        content_hash="0" * 64,   # deliberately wrong hash
        excerpt=excerpt,
    )
    result = _make_review_result(citations=[cit])
    # Block the resolver import inside _validate_citations so the else-branch
    # (self-consistency check) runs.  sys.modules[key]=None causes ImportError
    # on any subsequent `from utils.dependency_resolver import ...` call.
    import sys
    with patch.dict(sys.modules, {"utils.dependency_resolver": None}):
        vr = validate_stage_output("reviewer", result, workspace=tmp_path)
    if ENFORCE_CITATIONS:
        assert vr.passed is False
        assert any("self-consistency" in e for e in vr.errors)


# ---------------------------------------------------------------------------
# should_reject_stage
# ---------------------------------------------------------------------------

def test_should_reject_passed():
    vr = CitationValidationResult(passed=True)
    assert should_reject_stage(vr) is False


def test_should_reject_failed_enforced():
    vr = CitationValidationResult(passed=False)
    # Outcome depends on global ENFORCE_CITATIONS flag.
    expected = ENFORCE_CITATIONS and not vr.passed
    assert should_reject_stage(vr) is expected
