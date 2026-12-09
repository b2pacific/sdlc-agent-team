from __future__ import annotations

TOOL_GROUPS: dict[str, list[str]] = {
    "github_read": [
        "fetch_github_issue",
        "fetch_github_pr",
        "fetch_pr_diff",
        "search_github_repos",
    ],
    "github_write": [
        "post_pr_review",
    ],
    "web_read": [
        "fetch_url",
        "fetch_youtube_transcript",
        "fetch_rss_feed",
        "summarize_url",
        "web_search",
    ],
    "workspace_read": [
        # Defined in utils/workspace_tools.py — WORKSPACE_TOOL_DEFINITIONS.
        # Listed here so any agent whose can_read includes "workspace" picks
        # them up via AgentCapabilities.tools() without an extra wiring step.
        "read_workspace_file",
        "run_workspace_command",
    ],
    "dep_read": [
        "resolve_dependency",
        "read_dependency_source",
        "list_dependency_files",
        "get_binary_api_citation",
    ],
    "local_fs_read": [
        "read_local_file",
        "list_local_dir",
    ],
    "local_fs_write": [
        "write_local_file",
    ],
    "repo_discovery": [
        "locate_repo",
        "clone_if_missing",
    ],
}

# capability resource name -> tool groups it unlocks
CAPABILITY_TOOL_MAP: dict[str, list[str]] = {
    "external": ["github_read", "web_read"],
    "github_review": ["github_write"],
    "workspace": ["workspace_read"],
    "dependency_resolver": ["dep_read"],
    "local_files": ["local_fs_read"],
    "local_files_write": ["local_fs_write"],
    "repo_discovery": ["repo_discovery"],
}
