from __future__ import annotations
from dataclasses import dataclass


@dataclass(frozen=True)
class AgentCapabilities:
    agent_type: str
    can_read: frozenset
    can_write: frozenset
    can_trigger: frozenset

    def tools(self) -> list[str]:
        """Derive the allowed tool names from this agent's capability set."""
        from utils.tool_groups import CAPABILITY_TOOL_MAP, TOOL_GROUPS
        names: set[str] = set()
        for resource in self.can_read | self.can_write:
            for group in CAPABILITY_TOOL_MAP.get(resource, []):
                names.update(TOOL_GROUPS[group])
        return sorted(names)


CAPABILITY_MATRIX: dict[str, AgentCapabilities] = {
    "pm": AgentCapabilities(
        agent_type="pm",
        can_read=frozenset(["tasks", "workspace", "external", "local_files", "repo_discovery", "task_inbox"]),
        can_write=frozenset(["spec"]),
        can_trigger=frozenset(["research"]),
    ),
    "planner": AgentCapabilities(
        agent_type="planner",
        can_read=frozenset(["tasks", "workspace", "memories", "external", "local_files", "task_inbox"]),
        can_write=frozenset(["plans"]),
        can_trigger=frozenset(["research"]),
    ),
    "builder": AgentCapabilities(
        agent_type="builder",
        can_read=frozenset(["plans", "workspace", "local_files", "task_inbox"]),
        can_write=frozenset(["workspace"]),
        can_trigger=frozenset(),
    ),
    "coding": AgentCapabilities(
        agent_type="coding",
        can_read=frozenset([
            "tasks", "workspace", "plans", "qa_reports", "memories",
            "external", "local_files", "dependency_resolver", "task_inbox",
        ]),
        can_write=frozenset(["shell_exec", "workspace"]),
        can_trigger=frozenset(["research"]),
    ),
    "reviewer": AgentCapabilities(
        agent_type="reviewer",
        # `external` + `local_mcp_servers` + `local_skills` give the upgraded
        # tool-using reviewer access to GitHub PR fetch, workspace fs reads,
        # and the code-review-graph MCP for any repo. Existing callers (full_sdlc
        # path) are unaffected — they only emit ReviewResult, capability gates
        # don't fire for tools the agent never invokes.
        can_read=frozenset([
            "workspace", "plans", "external", "local_files",
            "local_mcp_servers", "local_skills", "dependency_resolver",
            "task_inbox",
        ]),
        can_write=frozenset(["shell_exec", "reviews", "github_review"]),
        can_trigger=frozenset(),
    ),
    "evidence_collector": AgentCapabilities(
        agent_type="evidence_collector",
        can_read=frozenset([
            "tasks", "workspace", "plans", "external", "memories", "local_files",
            "repo_discovery", "local_mcp_servers", "local_skills",
            "dependency_resolver", "task_inbox",
        ]),
        can_write=frozenset(["shell_exec", "artifacts"]),
        can_trigger=frozenset(["research"]),
    ),
    "review_synthesizer": AgentCapabilities(
        agent_type="review_synthesizer",
        can_read=frozenset([
            "plans", "workspace", "artifacts", "local_files", "dependency_resolver",
            "task_inbox",
        ]),
        can_write=frozenset(["shell_exec", "reviews", "github_review"]),
        can_trigger=frozenset(),
    ),
    "test_designer": AgentCapabilities(
        agent_type="test_designer",
        can_read=frozenset([
            "workspace", "plans", "memories", "local_files", "dependency_resolver", "task_inbox",
        ]),
        can_write=frozenset(["test_designs"]),
        can_trigger=frozenset(),
    ),
    "qa": AgentCapabilities(
        agent_type="qa",
        can_read=frozenset([
            "workspace", "plans", "test_designs", "local_files", "dependency_resolver", "task_inbox",
        ]),
        # workspace write: QA writes its generated test files (write_workspace_file).
        can_write=frozenset(["shell_exec", "workspace", "qa_reports"]),
        can_trigger=frozenset(),
    ),
    "context_scout": AgentCapabilities(
        agent_type="context_scout",
        # Pre-flight gatherer: web + GitHub + repo discovery + local FS. It
        # inspects a located repo by absolute path (local_files), not the task
        # workspace, so it does not hold the `workspace` capability. Writes
        # nothing to the workspace — only reports a ContextBundle and may set
        # workspace_path.
        can_read=frozenset([
            "tasks", "external", "local_files", "repo_discovery", "task_inbox",
        ]),
        can_write=frozenset(["artifacts"]),
        can_trigger=frozenset(),
    ),
    "decomposer": AgentCapabilities(
        agent_type="decomposer",
        # Splits a large task into a sub-task DAG. Reads the task + light context;
        # writes new tasks (like the scheduler) which the orchestrator then runs
        # via normal dependency-gated dispatch.
        can_read=frozenset(["tasks", "external", "local_files", "task_inbox"]),
        can_write=frozenset(["tasks"]),
        can_trigger=frozenset(),
    ),
    "verifier": AgentCapabilities(
        agent_type="verifier",
        # Reads the spec/plan/QA + workspace to trace criteria; writes generated
        # oracle test files into the workspace and runs them.
        can_read=frozenset([
            "tasks", "workspace", "plans", "qa_reports", "memories",
            "local_files", "task_inbox",
        ]),
        can_write=frozenset(["shell_exec", "workspace"]),
        can_trigger=frozenset(),
    ),
    "deliver": AgentCapabilities(
        agent_type="deliver",
        # Pushes the agent branch and opens a draft PR. The only stage that
        # uses credentials, and only through fixed, trusted code (no LLM shell).
        can_read=frozenset(["tasks", "workspace", "qa_reports", "task_inbox"]),
        can_write=frozenset(["external"]),
        can_trigger=frozenset(),
    ),
    "debugger": AgentCapabilities(
        agent_type="debugger",
        can_read=frozenset([
            "workspace", "qa_reports", "memories", "external", "local_files",
            "local_mcp_servers", "local_skills", "dependency_resolver",
            "task_inbox",
        ]),
        can_write=frozenset(["shell_exec", "workspace"]),
        can_trigger=frozenset(["research"]),
    ),
    "research": AgentCapabilities(
        agent_type="research",
        can_read=frozenset(["external", "local_files", "local_mcp_servers", "local_skills"]),
        can_write=frozenset(["artifacts", "local_files_write"]),
        can_trigger=frozenset(),
    ),
    "research_investigator": AgentCapabilities(
        agent_type="research_investigator",
        can_read=frozenset([
            "external", "local_files", "repo_discovery",
            "local_mcp_servers", "local_skills",
        ]),
        can_write=frozenset(["artifacts", "local_files_write"]),
        can_trigger=frozenset(),
    ),
    # Synthesizer has read-only access to artifacts produced by the investigator.
    # No external tool access — enforces the epistemic boundary: synthesizer can
    # only structure what the investigator verified.
    "research_synthesizer": AgentCapabilities(
        agent_type="research_synthesizer",
        can_read=frozenset(["artifacts"]),
        can_write=frozenset(["artifacts"]),
        can_trigger=frozenset(),
    ),
    "memory": AgentCapabilities(
        agent_type="memory",
        can_read=frozenset(["tasks", "memories", "local_files"]),
        can_write=frozenset(["memories"]),
        can_trigger=frozenset(),
    ),
    "reflection": AgentCapabilities(
        agent_type="reflection",
        can_read=frozenset(["tasks", "builds", "reviews", "qa_reports",
                             "debug_reports", "memories", "local_files"]),
        can_write=frozenset(["memories"]),
        can_trigger=frozenset(),
    ),
    "scheduler": AgentCapabilities(
        agent_type="scheduler",
        can_read=frozenset(["tasks", "schedules", "local_files"]),
        can_write=frozenset(["tasks", "schedules"]),
        can_trigger=frozenset(),
    ),
    "productivity": AgentCapabilities(
        agent_type="productivity",
        can_read=frozenset(["tasks", "external", "local_files"]),
        can_write=frozenset(["productivity_results"]),
        can_trigger=frozenset(),
    ),
    "content": AgentCapabilities(
        agent_type="content",
        can_read=frozenset(["tasks", "external", "memories", "local_files"]),
        can_write=frozenset(["workspace", "content_results"]),
        can_trigger=frozenset(),
    ),
    "chat": AgentCapabilities(
        agent_type="chat",
        # `task_inbox` write lets the chat agent post steering notes, additional
        # context, and graceful-cancel requests into a running task's inbox.
        # No other agent can write to it; the pipeline executor drains it
        # directly via db calls and audit-logs each drain as 'pipeline'.
        can_read=frozenset(["tasks", "conversations", "task_inbox"]),
        can_write=frozenset(["tasks", "conversations", "task_inbox"]),
        can_trigger=frozenset(),
    ),
    "synthesis": AgentCapabilities(
        agent_type="synthesis",
        can_read=frozenset(["tasks", "memories", "productivity_results",
                            "monitor_alerts", "knowledge", "local_files"]),
        can_write=frozenset(["briefings"]),
        can_trigger=frozenset(),
    ),
    "knowledge": AgentCapabilities(
        agent_type="knowledge",
        can_read=frozenset(["external", "local_files"]),
        can_write=frozenset(["knowledge"]),
        can_trigger=frozenset(),
    ),
    # The router emits two pipeline stages (`knowledge_ingest`, `knowledge_query`)
    # backed by the same knowledge agent instance — the action is encoded in
    # resolve_inputs (orchestrator/agent_registry.py). They share the agent's
    # permissions; aliasing them here keeps the validator and any future runtime
    # capability checks happy without an indirection table.
    "knowledge_ingest": AgentCapabilities(
        agent_type="knowledge_ingest",
        can_read=frozenset(["external", "local_files"]),
        can_write=frozenset(["knowledge"]),
        can_trigger=frozenset(),
    ),
    "knowledge_query": AgentCapabilities(
        agent_type="knowledge_query",
        can_read=frozenset(["external", "local_files"]),
        can_write=frozenset(["knowledge"]),
        can_trigger=frozenset(),
    ),
    "monitor": AgentCapabilities(
        agent_type="monitor",
        can_read=frozenset(["external", "local_files"]),
        can_write=frozenset(["monitor_alerts"]),
        can_trigger=frozenset(),
    ),
    # Comparison harness agents
    "reference_agent": AgentCapabilities(
        agent_type="reference_agent",
        can_read=frozenset(["external", "workspace", "local_files"]),
        can_write=frozenset(["shell_exec", "artifacts"]),
        can_trigger=frozenset(),
    ),
    "comparator": AgentCapabilities(
        agent_type="comparator",
        can_read=frozenset(["tasks", "artifacts", "local_files"]),
        can_write=frozenset(["artifacts"]),
        can_trigger=frozenset(),
    ),
}


KNOWN_RESOURCES = frozenset([
    "external_read",
    "workspace_read",
    "workspace_write",
    "shell_exec",
    "gmail",
    "calendar",
    "social_post",
    "internal_state_read",
    "knowledge_rw",
    "task_inbox",
])


def can_trigger_research(agent_type: str) -> bool:
    caps = CAPABILITY_MATRIX.get(agent_type)
    return caps is not None and "research" in caps.can_trigger


def can_use_local_tools(agent_type: str) -> bool:
    """Whether ``agent_type`` may be handed local Claude Code MCP/skill access."""
    caps = CAPABILITY_MATRIX.get(agent_type)
    return caps is not None and "local_mcp_servers" in caps.can_read


class CapabilityViolation(Exception):
    """Raised when an agent attempts an action outside its permission set."""

    def __init__(self, agent_type: str, action: str, resource: str):
        self.agent_type = agent_type
        self.action = action
        self.resource = resource
        super().__init__(
            f"[capability] '{agent_type}' is not permitted to {action} '{resource}'"
        )


def enforce_capability(agent_type: str, action: str, resource: str) -> bool:
    """Check that *agent_type* is allowed to perform *action* on *resource*.

    Raises CapabilityViolation when the action is not permitted.
    """
    caps = CAPABILITY_MATRIX.get(agent_type)
    if caps is None:
        raise CapabilityViolation(agent_type, action, resource)

    if action == "read":
        allowed = resource in caps.can_read
    elif action == "write":
        allowed = resource in caps.can_write
    elif action == "trigger":
        allowed = resource in caps.can_trigger
    else:
        raise ValueError(f"Unknown capability action: {action}")

    if not allowed:
        raise CapabilityViolation(agent_type, action, resource)
    return True
