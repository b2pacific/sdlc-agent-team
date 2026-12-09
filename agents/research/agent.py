from __future__ import annotations
"""
Research Agent — upgraded to use run_with_tools() with research-specific tools.

Cache check → tool-equipped LLM loop → ResearchResult.
"""
import json
import logging

from config import (
    RESEARCH_TTL_SECONDS,
    CLAUDE_CODE_RESEARCH_MAX_TURNS,
    CLAUDE_CODE_RESEARCH_MAX_BUDGET_USD,
)
from utils.retry import retry
from utils.result_types import ResearchResult
from utils.llm_client import run_with_tools, LlmTruncatedError
from utils.model_router import model_for
from utils.tool_runner import ToolRunner
from utils.capabilities import CAPABILITY_MATRIX

logger = logging.getLogger(__name__)


def _escape_literal_newlines(s: str) -> str:
    """Walk a JSON-like string and escape bare \\n/\\r/\\t inside string values.

    Claude sometimes writes multi-paragraph summaries with literal newline
    characters inside a JSON string, making json.loads() fail with
    "Invalid control character". This walks char-by-char tracking whether
    we're inside a string value and replaces bare control chars with their
    escaped equivalents.
    """
    out: list[str] = []
    in_string = False
    escape = False
    for ch in s:
        if escape:
            out.append(ch)
            escape = False
            continue
        if ch == "\\" and in_string:
            out.append(ch)
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            out.append(ch)
            continue
        if in_string and ch == "\n":
            out.append("\\n")
            continue
        if in_string and ch == "\r":
            out.append("\\r")
            continue
        if in_string and ch == "\t":
            out.append("\\t")
            continue
        out.append(ch)
    return "".join(out)


def _extract_research_json(raw: str) -> dict:
    """Extract and parse the JSON research result from a potentially messy LLM response.

    Handles:
    - Prose prefix/suffix (finds first { and last })
    - Markdown code fences wrapping the JSON
    - Literal newlines inside JSON string values (Claude multi-paragraph summaries)

    Raises ValueError if no valid JSON object can be extracted.
    """
    if not raw or not raw.strip():
        raise ValueError("empty response from research agent")

    # Find outermost JSON object boundaries
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"no JSON object found in research response: {raw[:200]!r}")

    candidate = raw[start : end + 1]

    # Fast path: clean JSON
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    # Repair path: escape literal control characters inside strings
    try:
        return json.loads(_escape_literal_newlines(candidate))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"could not parse research JSON after repair: {candidate[:200]!r}"
        ) from exc


RESEARCH_SYSTEM_PROMPT = """You are a research assistant. Your goal is to answer the given query
with accurate, well-sourced information.

You have access to tools:
- fetch_url: fetch any URL for text content (HTTP/HTTPS only)
- fetch_github_issue: fetch a GitHub issue
- fetch_github_pr: fetch a GitHub pull request
- fetch_pr_diff: fetch the diff of a GitHub PR
- search_github_repos: search GitHub repositories
- fetch_youtube_transcript: get transcript from a YouTube video
- fetch_rss_feed: fetch items from an RSS/Atom feed
- summarize_url: fetch and clean up text from a URL
- read_local_file: read a file from the local filesystem by absolute path (use when the query references a local path like /Users/... or /home/...)
- list_local_dir: list files and subdirectories under a local directory path (use to explore a repo or folder structure before reading specific files)
- write_local_file: write text content to a file at an absolute path on the local filesystem (use when the task asks you to save or write a file to a specific path)

Use these tools to gather information, then synthesise a comprehensive answer.

IMPORTANT — OUTPUT FORMAT RULES (strictly enforced):
1. Your FINAL response MUST be a single valid JSON object and nothing else.
2. Do NOT wrap it in markdown code fences (no ```json or ```).
3. Do NOT write any prose before or after the JSON.
4. Inside JSON string values, use the escape sequence \\n for newlines — never a literal newline character.
5. Start your response with { and end with }.

The JSON object must have exactly this shape:
{"insights": ["key insight 1", "key insight 2", ...], "sources": ["url1", "url2", ...], "summary": "A concise summary of findings"}

Rules — concreteness (an accurate answer is not enough; it must be actionable):
1. For technical/how-does-X-work queries, embed minimal CODE or config snippets in the
   relevant insight (fenced, e.g. ```python ... ```). Show, don't just describe.
2. Name specifics, not generalities: exact class/method/API names, config keys WITH their
   default values, and version-specific behavior where it matters. "A partition assignor"
   is weak; "the CooperativeStickyAssignor (KIP-429)" is strong.
3. For "X vs Y" / comparison queries, end with an explicit DECISION FRAMEWORK — "choose X
   when …, choose Y when …" — tied to concrete conditions, not vague trade-offs.
4. Ground each non-obvious claim in a source; prefer primary/authoritative sources over blogs.
"""


class ResearchAgent:
    def __init__(self, db=None):
        self._db = db

    def run(self, query: str, task_id: str = "", task_context: str = "",
            deep: bool = False) -> ResearchResult:
        logger.info(f"Researching: {query[:80]} deep={deep}")

        # Check DB cache first.  Time-sensitive queries get a shorter TTL (1/7th).
        if self._db:
            _time_sensitive_keywords = ("latest", "current", "today", "now",
                                        "recent", "this week", "this month",
                                        "breaking", "live", "real-time")
            _lower_q = query.lower()
            if any(kw in _lower_q for kw in _time_sensitive_keywords):
                _max_age = RESEARCH_TTL_SECONDS // 7
            else:
                _max_age = RESEARCH_TTL_SECONDS
            cached = self._db.find_research(query, max_age=_max_age)
            if cached:
                logger.info(f"Research cache hit for: {query[:80]}")
                return ResearchResult(
                    insights=cached["insights"],
                    sources=cached["sources"],
                    summary=cached.get("summary", ""),
                )

        caps = CAPABILITY_MATRIX["research"]
        tool_runner = ToolRunner(allowed_tools=caps.tools())

        context_note = f"\n\nAdditional context: {task_context}" if task_context else ""
        messages = [
            {"role": "system", "content": RESEARCH_SYSTEM_PROMPT},
            {"role": "user", "content": f"Research query: {query}{context_note}"},
        ]

        # research_deep pipeline pins this; otherwise stay on the FAST-tier
        # defaults (10 turns / $0.25). The floor values here come from the
        # env-tunable per-agent overrides — see config.py.
        opts = None
        if deep:
            opts = {
                "max_turns": max(30, CLAUDE_CODE_RESEARCH_MAX_TURNS),
                "max_budget_usd": max(5.0, CLAUDE_CODE_RESEARCH_MAX_BUDGET_USD),
            }
            logger.info(f"Deep research mode: opts_override={opts}")

        try:
            raw = retry(lambda: run_with_tools(
                messages, tool_runner.definitions, tool_runner,
                model=model_for("research"),
                opts_override=opts,
                agent="research",
            ))
        except LlmTruncatedError as exc:
            # The SDK cut the stream off mid-investigation. The salvaged
            # text is narration ("Let me read the next file…"), not an
            # answer. Surface as a real failure so the pipeline marks the
            # task `failed` with this in error_message — instead of
            # silently writing a 122-byte empty research.md.
            raise RuntimeError(
                f"Research truncated ({exc.reason}) after {exc.num_turns} turns. "
                f"For deep multi-file research, pin "
                f"'Pipeline type: research_deep' in the task description, "
                f"or raise CLAUDE_CODE_RESEARCH_MAX_TURNS / "
                f"CLAUDE_CODE_RESEARCH_MAX_BUDGET_USD in .env. "
                f"Last narration captured: {exc.salvaged[:300]!r}"
            ) from exc
        except Exception as e:
            logger.error(f"Research agent LLM call failed: {e}")
            # Fall back to legacy method
            from agents.research.llm import query_research
            result = retry(lambda: query_research(query, task_context=task_context))
            return ResearchResult(
                insights=result.get("insights", []),
                sources=result.get("sources", []),
                summary=result.get("summary", ""),
            )

        try:
            data = _extract_research_json(raw)
        except ValueError:
            # Soft case: model forgot the JSON format. Re-prompt once
            # with the bad output appended and an explicit "wrap up now,
            # no more tool calls" instruction. Catches transient format
            # slips without burning more investigation budget.
            logger.warning(
                f"Research output not valid JSON ({len(raw)} chars); "
                "re-prompting once for the required schema"
            )
            retry_messages = messages + [
                {"role": "assistant", "content": raw},
                {"role": "user", "content":
                    "Your previous response did not match the required JSON "
                    "schema. Do NOT make any more tool calls. Using only "
                    "what you already learned, respond with ONLY this JSON "
                    "object (no prose, no markdown code fences):\n"
                    '{"insights": [...], "sources": [...], "summary": "..."}'},
            ]
            try:
                raw2 = run_with_tools(
                    retry_messages, tool_runner.definitions, tool_runner,
                    model=model_for("research"),
                    opts_override=opts,
                    agent="research",
                )
                data = _extract_research_json(raw2)
            except (ValueError, LlmTruncatedError) as exc:
                # Second attempt also failed. Surface — do NOT return an
                # empty ResearchResult that the pipeline executor would
                # then write to research.md and mark `completed`.
                raise RuntimeError(
                    f"Research produced no valid JSON after retry. "
                    f"First raw output ({len(raw)} chars): {raw[:300]!r}. "
                    f"Retry error: {exc}"
                ) from exc

        return ResearchResult(
            insights=data.get("insights", []),
            sources=data.get("sources", []),
            summary=data.get("summary", ""),
        )
