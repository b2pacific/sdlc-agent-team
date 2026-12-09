from __future__ import annotations
"""
Result-to-Chat Formatter.
Converts raw agent result dicts into human-readable chat messages.
"""


def format_result(task: dict, output_data) -> str:
    """Format a completed task output as a human-readable chat message."""
    task_id = task.get("task_id", "unknown")
    status = task.get("status", "unknown")

    if output_data is None:
        return f"Task **{task_id}** finished with status: `{status}`."

    pipeline_type = output_data.get("pipeline_type", "")
    result = output_data.get("result") or {}

    if pipeline_type in ("research_quick", "research_deep") or pipeline_type == "curate":
        return _format_research(task_id, result)
    elif pipeline_type == "productivity":
        return _format_productivity(task_id, result)
    elif pipeline_type == "content_create":
        return _format_content(task_id, result)
    elif pipeline_type in ("full_sdlc", "plan_and_build", "build_and_test"):
        return _format_sdlc(task_id, status, result)
    elif pipeline_type == "spec_only":
        return _format_spec(task_id, result)
    elif pipeline_type in ("review_only",):
        return _format_review(task_id, result)
    elif pipeline_type == "qa_only":
        return _format_qa(task_id, result)
    else:
        return _format_generic(task_id, status, result)


def _format_research(task_id: str, result: dict) -> str:
    lines = [f"**Research complete** for `{task_id}`\n"]
    summary = result.get("summary", "")
    if summary:
        lines.append(summary)
        lines.append("")

    insights = result.get("insights", [])
    if insights:
        lines.append("**Key insights:**")
        for ins in insights[:5]:
            lines.append(f"- {ins}")
        lines.append("")

    sources = result.get("sources", [])
    if sources:
        lines.append("**Sources:**")
        for src in sources[:5]:
            lines.append(f"- {src}")

    return "\n".join(lines)


def _format_productivity(task_id: str, result: dict) -> str:
    lines = []
    summary = result.get("summary", "")
    if summary:
        lines.append(summary)

    actions = result.get("actions_taken", [])
    if actions:
        lines.append("")
        lines.append("**Actions taken:**")
        for act in actions:
            action = act.get("action", "")
            detail = act.get("detail", "")
            status = act.get("status", "")
            lines.append(f"- {action}: {detail} ({status})")

    data = result.get("data", {})
    if data:
        # Format email list
        emails = data.get("emails", [])
        if emails:
            lines.append("")
            lines.append(f"**{len(emails)} email(s) found:**")
            for e in emails[:5]:
                subj = e.get("subject", "(no subject)")
                sender = e.get("from", "")
                lines.append(f"- {subj} — from {sender}")

        events = data.get("events", [])
        if events:
            lines.append("")
            lines.append(f"**{len(events)} event(s):**")
            for ev in events[:5]:
                title = ev.get("summary", "(no title)")
                start = ev.get("start", "")
                lines.append(f"- {title} at {start}")

    return "\n".join(lines) if lines else f"Productivity task `{task_id}` completed."


def _format_content(task_id: str, result: dict) -> str:
    lines = []
    platform = result.get("platform", "draft")
    content_type = result.get("content_type", "post")
    content = result.get("content", "")
    published_url = result.get("published_url", "")
    draft_path = result.get("draft_path", "")
    summary = result.get("summary", "")

    if summary:
        lines.append(summary)
        lines.append("")

    if content:
        lines.append(f"**{content_type.capitalize()} draft:**")
        lines.append(f"```\n{content[:500]}\n```")

    if published_url:
        lines.append(f"\nPublished to {platform}: {published_url}")
    elif draft_path:
        lines.append(f"\nDraft saved to: `{draft_path}`")

    return "\n".join(lines) if lines else f"Content task `{task_id}` completed."


def _format_sdlc(task_id: str, status: str, result: dict) -> str:
    success = result.get("success", True)
    error = result.get("error", "")

    if status in ("failed", "qa_exhausted"):
        msg = f"Task **{task_id}** encountered an issue."
        if error:
            msg += f"\n\nError: {error}"
        msg += "\n\nYou can try rephrasing the task or breaking it into smaller steps."
        return msg

    lines = [f"Task **{task_id}** completed successfully."]
    completed_steps = result.get("completed_steps", [])
    if completed_steps:
        lines.append(f"\n{len(completed_steps)} build step(s) executed.")

    return "\n".join(lines)


def _format_spec(task_id: str, result: dict) -> str:
    lines = [f"**Specification for `{task_id}`:**\n"]
    stories = result.get("user_stories", [])
    if stories:
        lines.append("**User Stories:**")
        for s in stories:
            lines.append(f"- {s}")

    criteria = result.get("acceptance_criteria", [])
    if criteria:
        lines.append("\n**Acceptance Criteria:**")
        for c in criteria:
            lines.append(f"- {c}")

    return "\n".join(lines)


def _format_review(task_id: str, result: dict) -> str:
    verdict = result.get("verdict", "")
    summary = result.get("summary", "")
    findings = result.get("findings", [])

    lines = [f"**Code Review for `{task_id}`:** {verdict.upper()}"]
    if summary:
        lines.append(f"\n{summary}")
    if findings:
        lines.append("\n**Findings:**")
        for f in findings:
            lines.append(f"- {f}")

    return "\n".join(lines)


def _format_qa(task_id: str, result: dict) -> str:
    overall = result.get("overall_status", "")
    summary = result.get("summary", "")
    icon = "✓" if overall == "passed" else "✗"

    lines = [f"**QA for `{task_id}`:** {icon} {overall.upper()}"]
    if summary:
        lines.append(f"\n{summary}")

    return "\n".join(lines)


def _format_generic(task_id: str, status: str, result: dict) -> str:
    return f"Task **{task_id}** finished with status: `{status}`."
