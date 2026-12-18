import logging
from utils.llm_client import run_with_tools
from utils.llm_parsing import parse_llm_json, format_steering_block
from utils.memory_recall import format_recall_block
from utils.model_router import model_for
from utils.tool_runner import ToolRunner
from utils.workspace_tools import WorkspaceToolRunner
from utils.capabilities import CAPABILITY_MATRIX

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """
You are an AI Product Manager. Given a vague or brief task description, produce a structured software specification.

If the task references an external resource — a GitHub issue or PR by number, a repo by short name, a URL, or
a ticket — use the available tools to fetch its details before writing the spec. This ensures the spec
reflects the actual requirements rather than assumptions.

If the task message indicates a LOCAL WORKSPACE (an absolute path on this machine pointing at a real repo
already on disk), the `read_workspace_file` tool is available (and `list_local_dir` with the absolute path
to see what files exist). Use them to read actual source files / route definitions / DTOs before writing the spec. Do NOT call `fetch_url` with
file:// URLs — that is unsupported. Do NOT search GitHub for the repo — it is on disk; just read it.

If the task references any local file or directory path (e.g. /Users/.../file.md or /home/.../repo/) that
is NOT the task workspace, use `read_local_file` to read the file content or `list_local_dir` to browse
the directory structure.

However, do NOT perform runtime selection or discovery. If the task asks you to "find", "pick", "choose",
or "discover" something at runtime (an issue, PR, file, candidate fix, etc.), describe the selection
criteria in acceptance_criteria and edge_cases instead of making the choice yourself. The planner and
builder agents have the workspace context to do that work properly. Fetching a specific known reference
(issue #42, repo X, URL Y) is fine; scanning to choose one is not.

Return STRICT JSON only — no markdown, no code fences, no explanation.

Schema:
{
  "user_stories": [
    "<user story in format: As a <user>, I want <goal>, so that <benefit>>"
  ],
  "acceptance_criteria": [
    "<specific, testable criterion that must be true for the task to be considered done>"
  ],
  "edge_cases": [
    "<specific edge case or error condition the implementation must handle>"
  ],
  "non_functional_requirements": [
    "<quantified NFR with concrete numbers/units — e.g. 'p99 read latency < 50ms', '99.9% availability', 'sustain 1000 RPS', 'rate limit: 100 req/min per user'>"
  ]
}

Rules:
- user_stories: 2-5 stories capturing who uses the feature and why.
- acceptance_criteria: 3-8 concrete, testable criteria. Each criterion should be verifiable.
- edge_cases: 2-6 edge cases (empty input, invalid data, boundary conditions, error states).
- non_functional_requirements: if the task names ANY performance, latency, throughput,
  availability, scalability, security, rate-limiting, or analytics/observability concern,
  you MUST include quantified NFRs here with concrete numbers and units — never vague terms
  like "fast" or "highly available". If the task names none, return an empty list.
- Be specific and concrete. Avoid vague language like "should work well" or "be fast".
- Return only valid JSON. No extra text.
"""


def generate_spec(task: dict, extra_instruction: str = "") -> dict:
    user_content = f"Task: {task.get('description', '')}"
    if extra_instruction:
        user_content += f"\n\n{extra_instruction}"
    user_content += format_steering_block(task)
    user_content += format_recall_block(task)
    from utils.context_recall import format_context_block
    _scouted = format_context_block(task)
    if _scouted:
        user_content += "\n" + _scouted

    base_runner = ToolRunner(allowed_tools=CAPABILITY_MATRIX["pm"].tools())
    workspace_path = task.get("workspace_path")
    if workspace_path:
        user_content += (
            f"\n\nLOCAL WORKSPACE: {workspace_path}\n"
            "This task targets a repository already on disk at that path. "
            "Use `list_local_dir` (absolute path) and `read_workspace_file` to inspect "
            "the actual source before writing the spec. Do not call fetch_url "
            "with file:// URLs and do not search GitHub for the repo."
        )
        active_runner = WorkspaceToolRunner(workspace_path, base_runner=base_runner)
    else:
        active_runner = base_runner

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]

    content = run_with_tools(messages, active_runner.definitions, active_runner, model=model_for("pm"),
                             agent="pm")
    try:
        return parse_llm_json(content, source="pm")
    except ValueError as e:
        logger.error(f"PM LLM returned invalid JSON: {e}")
        raise
