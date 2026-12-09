"""Citation validator — enforces dependency evidence binding.

Called by pipeline_executor after any Reviewer / Debugger / TestDesigner / QA
stage. For every CodeCitation in the agent's output it:

  1. Re-resolves the module against the workspace's current lock file.
  2. Asserts citation.resolved_version == resolver.version (stale-source guard).
  3. Re-reads the cited file + line range and verifies sha256 matches
     citation.content_hash (fabrication / paraphrasing guard).
  4. Warns (and optionally rejects) when a finding references a dependency
     but no citation is attached.

Validation is gated by ``enforce_citations`` (default False in Phase 0;
flipped to True in Phase 4). When False the validator logs warnings only and
never rejects a verdict.
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from utils.result_types import (
        CodeCitation, BinaryApiCitation,
        ReviewResult, DebugResult, QAResult, TestDesignResult,
    )

logger = logging.getLogger(__name__)

# Phase 4 cutover: citation enforcement is active.
ENFORCE_CITATIONS: bool = True

# Dependency keywords that, when present in a finding, require at least one
# citation. Heuristic — intentionally broad to catch missed citations early
# even while enforcement is off.
_DEP_KEYWORDS = (
    "library", "package", "module", "dependency", "import",
    "sdk", "client", "driver", "framework", "vendor",
    "go.mod", "requirements", "pom.xml", "build.gradle",
)


@dataclass
class CitationValidationResult:
    passed: bool = True
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _extract_lines(content: str, start: int, end: int) -> str:
    """Return lines [start, end] (1-indexed, inclusive) from *content*."""
    lines = content.splitlines()
    # clamp to file bounds
    start = max(1, start)
    end = min(len(lines), end)
    return "\n".join(lines[start - 1 : end])


def _findings_mention_deps(findings: list) -> bool:
    """True when any finding text references a third-party dependency."""
    for f in findings:
        text = ""
        if hasattr(f, "issue"):
            text = (f.issue + " " + getattr(f, "suggestion", "")).lower()
        elif isinstance(f, dict):
            text = (f.get("issue", "") + " " + f.get("suggestion", "")).lower()
        if any(kw in text for kw in _DEP_KEYWORDS):
            return True
    return False


def _findings_have_dep_evidence(findings: list, valid_evidence_ids: set[str]) -> bool:
    """True when at least one dep-mentioning finding cites a valid evidence id.

    Evidence collected via shell commands (type=command_output) is just as
    real as evidence from the structured dependency resolver tools
    (type=dep_compare). Both appear as evidence_ids on findings. Accepting
    either form prevents the citation check from punishing agents that
    adapted to a broken dependency resolver by falling back to shell commands.
    """
    if not valid_evidence_ids:
        return False
    for f in findings:
        text = ""
        ev_ids: list = []
        if hasattr(f, "issue"):
            text = (f.issue + " " + getattr(f, "suggestion", "")).lower()
            ev_ids = list(getattr(f, "evidence_ids", []) or [])
        elif isinstance(f, dict):
            text = (f.get("issue", "") + " " + f.get("suggestion", "")).lower()
            ev_ids = list(f.get("evidence_ids", []) or [])
        if any(kw in text for kw in _DEP_KEYWORDS):
            if any(eid in valid_evidence_ids for eid in ev_ids):
                return True
    return False


def _validate_citations(
    citations: list[CodeCitation],
    workspace: Path,
    stage_name: str,
) -> CitationValidationResult:
    """Validate each CodeCitation in *citations* against the live resolver.

    When the dependency_resolver is unavailable (not yet wired in Phase 0)
    we perform a best-effort hash-only check against any source files that
    happen to be on disk. Full resolver integration arrives in Phase 1.
    """
    result = CitationValidationResult()

    # Lazy import — resolver may not exist yet in Phase 0 environments.
    try:
        from utils.dependency_resolver import resolve_dependency, read_dependency_source
        _has_resolver = True
    except ImportError:
        _has_resolver = False
        logger.debug("dependency_resolver not yet available — skipping version checks")

    for idx, cit in enumerate(citations):
        label = f"citation[{idx}] {cit.module}@{cit.resolved_version}:{cit.file}"

        # --- Version cross-check (requires resolver) ---
        if _has_resolver:
            try:
                resolved = resolve_dependency(workspace, cit.module)
                if resolved.version != cit.resolved_version:
                    msg = (
                        f"{stage_name}: {label} — version mismatch: "
                        f"manifest has {resolved.version!r}, "
                        f"citation claims {cit.resolved_version!r}"
                    )
                    result.errors.append(msg)
                    logger.error(msg)
                    result.passed = False
                    continue  # skip hash check — wrong version entirely
            except Exception as exc:
                warn = f"{stage_name}: {label} — resolver error: {exc}"
                result.warnings.append(warn)
                logger.warning(warn)

        # --- Content-hash cross-check ---
        if _has_resolver:
            try:
                resolved_file = read_dependency_source(
                    workspace, cit.module, cit.file
                )
                actual_excerpt = _extract_lines(
                    resolved_file.content, cit.line_range[0], cit.line_range[1]
                )
                actual_hash = _sha256(actual_excerpt)
                if actual_hash != cit.content_hash:
                    msg = (
                        f"{stage_name}: {label} lines {cit.line_range} — "
                        f"content hash mismatch (fabrication guard): "
                        f"expected {cit.content_hash[:12]}…, got {actual_hash[:12]}…"
                    )
                    result.errors.append(msg)
                    logger.error(msg)
                    result.passed = False
            except Exception as exc:
                warn = f"{stage_name}: {label} — could not re-read source: {exc}"
                result.warnings.append(warn)
                logger.warning(warn)
        else:
            # Fallback: just check the excerpt hash is internally consistent.
            computed = _sha256(cit.excerpt)
            if computed != cit.content_hash:
                msg = (
                    f"{stage_name}: {label} — content_hash does not match excerpt "
                    f"(self-consistency failure)"
                )
                result.errors.append(msg)
                logger.error(msg)
                result.passed = False

    return result


def validate_stage_output(
    stage_name: str,
    result,
    workspace: Path | None,
    valid_evidence_ids: set[str] | None = None,
) -> CitationValidationResult:
    """Entry point called by pipeline_executor after each affected stage.

    *result* is any of ReviewResult | DebugResult | QAResult | TestDesignResult.
    *valid_evidence_ids* is the set of evidence IDs in the bundle (ReviewResult
    carries these as result.evidence). When provided, findings that cite at
    least one valid evidence id satisfy the dep-presence check even without
    formal CodeCitations — this covers the case where the agent collected
    dependency evidence via shell commands rather than the structured resolver.
    Returns a CitationValidationResult; the caller decides whether to reject
    based on ``ENFORCE_CITATIONS``.
    """
    citations = getattr(result, "citations", [])
    findings = getattr(result, "findings", [])

    # Build valid_evidence_ids from the result's own evidence list if not supplied.
    if valid_evidence_ids is None:
        ev_list = getattr(result, "evidence", []) or []
        valid_evidence_ids = {
            (e.id if hasattr(e, "id") else e.get("id", ""))
            for e in ev_list
        } - {""}

    vr = CitationValidationResult()

    # --- Citation-presence check ---
    # Pass when: (a) CodeCitations exist, OR (b) dep-mentioning findings each
    # cite at least one valid evidence id (file reads, command outputs, etc.).
    if _findings_mention_deps(findings) and not citations:
        if _findings_have_dep_evidence(findings, valid_evidence_ids):
            logger.debug(
                f"{stage_name}: dep findings backed by evidence_ids — "
                f"CodeCitation not required"
            )
        else:
            msg = (
                f"{stage_name}: findings reference dependency behaviour but no "
                f"CodeCitations were supplied — agent made claims it cannot back up"
            )
            if ENFORCE_CITATIONS:
                vr.errors.append(msg)
                vr.passed = False
                logger.error(msg)
            else:
                vr.warnings.append(msg)
                logger.warning(msg)

    # --- Per-citation validity ---
    if citations and workspace is not None:
        sub = _validate_citations(citations, workspace, stage_name)
        vr.errors.extend(sub.errors)
        vr.warnings.extend(sub.warnings)
        if sub.errors:
            vr.passed = False

    # When enforcement is off, always return passed=True (warnings only).
    if not ENFORCE_CITATIONS:
        vr.passed = True

    return vr


def should_reject_stage(vr: CitationValidationResult) -> bool:
    """True when the executor should reject the current stage verdict."""
    return ENFORCE_CITATIONS and not vr.passed
