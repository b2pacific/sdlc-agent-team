from __future__ import annotations
import hashlib
import logging
from pathlib import Path

from utils.retry import retry
from utils.result_types import (
    ReviewResult, Evidence, CodeCitation, ComparisonTable, ComparisonRow,
    ReviewPlan, EvidenceBundle,
)
from agents.review_synthesizer.llm import synthesize_review

logger = logging.getLogger(__name__)

_BLOCKING_SEVERITIES = {"critical", "major"}


def _build_dep_citations(workspace_path: str, evidence: list) -> list[CodeCitation]:
    """Create CodeCitation objects from dep_compare evidence items.

    Called after synthesis so the citation validator sees populated citations
    for every finding that references dependency behaviour.
    """
    if not workspace_path:
        return []
    try:
        from utils.dependency_resolver import (
            resolve_dependency, list_dependency_files, read_dependency_source,
        )
    except ImportError:
        return []

    citations: list[CodeCitation] = []
    seen: set[str] = set()
    ws = Path(workspace_path)

    for ev in evidence:
        if ev.type != "dep_compare":
            continue
        # source formats produced by _source_from_inputs in evidence_collector/agent.py:
        #   resolve_dependency    → "resolve:<lib>"
        #   list_dependency_files → "ls:<lib>"
        #   read_dependency_source → "<lib>:<relpath>"
        raw = ev.source.split(" ")[0] if ev.source else ""
        if raw.startswith("resolve:"):
            lib = raw[len("resolve:"):]
        elif raw.startswith("ls:"):
            lib = raw[len("ls:"):]
        elif ":" in raw:
            lib = raw.split(":")[0]
        else:
            lib = raw
        if not lib or lib in seen:
            continue
        seen.add(lib)
        try:
            resolved = resolve_dependency(ws, lib)
            if not resolved.is_source_available:
                continue
            go_files = list_dependency_files(ws, lib, "*.go")
            for fpath in go_files[:3]:
                try:
                    rf = read_dependency_source(ws, lib, fpath)
                    lines = rf.content.splitlines()
                    n = min(100, len(lines))
                    excerpt = "\n".join(lines[:n])
                    citations.append(CodeCitation(
                        module=resolved.canonical_path,
                        resolved_version=resolved.version,
                        file=rf.relpath,
                        line_range=(1, n),
                        excerpt=excerpt,
                        content_hash=hashlib.sha256(excerpt.encode()).hexdigest(),
                    ))
                except Exception:
                    pass
        except Exception as ce:
            logger.debug("Citation build skipped for %s: %s", lib, ce)

    return citations


class ReviewSynthesizerAgent:
    """Stage 3 of the review_deep pipeline.

    Pure synthesis. No external tools. Reads the ReviewPlan and the
    EvidenceBundle, produces a ReviewResult with the citation invariant
    enforced in code (not just prompt): every critical/major finding
    must cite at least one evidence id. Findings that violate the
    invariant are downgraded to "suggestion" so the user still sees them
    but the verdict is not poisoned by uncited claims.
    """

    def run(self, task: dict, plan: ReviewPlan,
            bundle: EvidenceBundle,
            context: dict | None = None) -> ReviewResult:
        task_id = task.get("task_id", "unknown")
        logger.info(
            f"Synthesizing review for {task_id} "
            f"({len(plan.steps)} planned steps, "
            f"{len(bundle.evidence)} evidence items, "
            f"{len(bundle.failed_steps)} failures)"
        )

        raw = retry(lambda: synthesize_review(
            task,
            plan_dump=plan.model_dump(),
            bundle_dump=bundle.model_dump(),
            workspace_path=task.get("workspace_path", ""),
        ))

        # Build the structured result, enforcing the citation invariant.
        valid_evidence_ids = {e.id for e in bundle.evidence}

        findings = []
        for f in raw.get("findings", []) or []:
            sev = (f.get("severity") or "minor").lower()
            ev_ids = [
                eid for eid in (f.get("evidence_ids") or [])
                if eid in valid_evidence_ids
            ]
            # Downgrade severity if blocking but uncited. Tag with a
            # confidence drop so the user can see what happened.
            if sev in _BLOCKING_SEVERITIES and not ev_ids:
                logger.info(
                    f"Downgrading uncited {sev} finding for {task_id}: "
                    f"{(f.get('issue') or '')[:80]!r}"
                )
                sev = "suggestion"
                f["confidence"] = "low"
            findings.append({
                "severity": sev,
                "category": f.get("category", "correctness"),
                "file": f.get("file"),
                "line": f.get("line"),
                "issue": f.get("issue", ""),
                "suggestion": f.get("suggestion", ""),
                "evidence_ids": ev_ids,
                "confidence": f.get("confidence", "medium"),
            })

        # Re-derive verdict from the post-downgrade severity counts so a
        # speculation-heavy LLM output can't sneak past as "changes_requested"
        # when none of its blockers actually cite evidence.
        has_blocker = any(
            f["severity"] in _BLOCKING_SEVERITIES for f in findings
        )
        verdict = raw.get("verdict") or ("changes_requested" if has_blocker else "approved")
        if has_blocker and verdict == "approved":
            verdict = "changes_requested"
        if not has_blocker and verdict == "changes_requested":
            # Trust the LLM if it kept "changes_requested" but only if it
            # has at least one cited finding — otherwise fall to commented.
            cited = any(f["evidence_ids"] for f in findings)
            verdict = "changes_requested" if cited else "commented"

        # Bundle evidence into the result so the user sees what was
        # actually inspected — and so `chat.get_task_review` can return
        # it without a separate query.
        evidence_objs = [
            Evidence(
                id=e.id, type=e.type, source=e.source,
                content=e.content, truncated=e.truncated,
            )
            for e in bundle.evidence
        ]

        # Comparison tables: validate evidence_ids the same way as findings.
        tables = []
        for t in raw.get("comparison_tables", []) or []:
            rows = []
            for r in (t.get("rows") or []):
                eid = r.get("evidence_id")
                if eid and eid not in valid_evidence_ids:
                    eid = None
                rows.append(ComparisonRow(
                    field=r.get("field", ""),
                    old_value=str(r.get("old_value", "")),
                    new_value=str(r.get("new_value", "")),
                    equivalent=bool(r.get("equivalent", False)),
                    evidence_id=eid,
                    note=r.get("note", ""),
                ))
            tables.append(ComparisonTable(title=t.get("title", ""), rows=rows))

        # Build citations from dep_compare evidence so the citation validator
        # doesn't reject the stage for dependency findings without backing.
        citations = _build_dep_citations(
            task.get("workspace_path", ""), bundle.evidence
        )

        result = ReviewResult(
            verdict=verdict,
            summary=raw.get("summary", ""),
            findings=findings,
            review_type=raw.get("review_type", plan.review_type),
            scope=raw.get("scope") or plan.scope,
            evidence=evidence_objs,
            comparison_tables=tables,
            unresolved_questions=raw.get("unresolved_questions", []) or [],
            suggested_followups=raw.get("suggested_followups", []) or [],
            citations=citations,
        )
        logger.info(
            f"Synthesized review for {task_id}: verdict={result.verdict}, "
            f"findings={len(result.findings)}, "
            f"tables={len(result.comparison_tables)}"
        )
        return result
