from __future__ import annotations
import logging
import os
import urllib.request
import urllib.error
from pathlib import Path
from utils.github_client import get_github_client, _is_github_url
from utils.html_text import is_html, read_html

logger = logging.getLogger(__name__)

PAGE_CHARS = 20_000                 # text of a web page returned per call
_PAGE_MAX_BYTES = 5_000_000

# ---------------------------------------------------------------------------
# Unified tool registry — single source of truth for all tool definitions.
# ---------------------------------------------------------------------------

TOOL_REGISTRY: dict[str, dict] = {
    "fetch_github_issue": {
        "type": "function",
        "function": {
            "name": "fetch_github_issue",
            "description": (
                "Fetch the title, body, and comments of a GitHub issue. "
                "Use this when the task references a GitHub issue by number."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": (
                            "Repository as 'owner/name' or a short name (e.g. 'repo-a'). "
                            "Short names are resolved using the configured GITHUB_ORG."
                        ),
                    },
                    "number": {"type": "integer", "description": "Issue number."},
                },
                "required": ["repo", "number"],
            },
        },
    },
    "fetch_github_pr": {
        "type": "function",
        "function": {
            "name": "fetch_github_pr",
            "description": (
                "Fetch the title, body, and review comments of a GitHub pull request. "
                "Use this when the task references a GitHub PR by number."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository as 'owner/name' or a short alias."},
                    "number": {"type": "integer", "description": "Pull request number."},
                },
                "required": ["repo", "number"],
            },
        },
    },
    "fetch_pr_diff": {
        "type": "function",
        "function": {
            "name": "fetch_pr_diff",
            "description": "Fetch the unified diff of a GitHub pull request (capped at 20 KB).",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository as 'owner/name' or a short alias."},
                    "number": {"type": "integer", "description": "Pull request number."},
                },
                "required": ["repo", "number"],
            },
        },
    },
    "post_pr_review": {
        "type": "function",
        "function": {
            "name": "post_pr_review",
            "description": "Post a review comment on a GitHub pull request.",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository as 'owner/name'."},
                    "number": {"type": "integer", "description": "Pull request number."},
                    "body": {"type": "string", "description": "Review comment body."},
                    "verdict": {
                        "type": "string",
                        "enum": ["approve", "request-changes", "comment"],
                        "description": "Review verdict.",
                    },
                },
                "required": ["repo", "number", "body"],
            },
        },
    },
    "fetch_url": {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": (
                "Fetch the text content of any URL — documentation, API responses, "
                "Jira/Linear tickets, etc. Web pages come as plain text. Long ones come "
                "in parts: when `truncated` is true, call again with start set to "
                "`next_start` if you need more."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "The URL to fetch."},
                    "start": {"type": "integer",
                              "description": "Character to start from. Default 0."},
                    "include_links": {
                        "type": "boolean",
                        "description": "Also list the page's links. Default false."},
                },
                "required": ["url"],
            },
        },
    },
    "search_github_repos": {
        "type": "function",
        "function": {
            "name": "search_github_repos",
            "description": (
                "Search GitHub for repositories matching a keyword. "
                "Use this to discover the full name of a repo when only a rough name is known."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords."},
                },
                "required": ["query"],
            },
        },
    },
    "fetch_youtube_transcript": {
        "type": "function",
        "function": {
            "name": "fetch_youtube_transcript",
            "description": (
                "Fetch the transcript of a YouTube video by URL or video ID. "
                "Falls back to video metadata if no transcript is available."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url_or_id": {"type": "string", "description": "YouTube video URL or video ID."},
                },
                "required": ["url_or_id"],
            },
        },
    },
    "fetch_rss_feed": {
        "type": "function",
        "function": {
            "name": "fetch_rss_feed",
            "description": (
                "Parse an RSS or Atom feed URL and return the latest items "
                "(title, link, summary, date)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "feed_url": {"type": "string", "description": "RSS or Atom feed URL."},
                    "max_items": {"type": "integer", "description": "Maximum number of items to return.", "default": 10},
                },
                "required": ["feed_url"],
            },
        },
    },
    "summarize_url": {
        "type": "function",
        "function": {
            "name": "summarize_url",
            "description": "Fetch a URL as readable text. Same as fetch_url.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL to fetch and summarise."},
                },
                "required": ["url"],
            },
        },
    },
    "web_search": {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the public web and return a ranked list of results "
                "(title, url, snippet). Use this to DISCOVER pages when you don't "
                "already have a URL — documentation, library behaviour, API specs, "
                "error messages, standards, or general facts. Follow up with "
                "fetch_url / summarize_url on the most relevant result to read it "
                "in full. Prefer this over asking the user for anything you could "
                "look up yourself."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query keywords."},
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum results to return (default from config).",
                    },
                },
                "required": ["query"],
            },
        },
    },
    # ------------------------------------------------------------------
    # Dependency resolver tools — safe third-party source access.
    # These replace raw filesystem globbing of $GOPATH/pkg/mod etc.
    # ------------------------------------------------------------------
    "resolve_dependency": {
        "type": "function",
        "function": {
            "name": "resolve_dependency",
            "description": (
                "Resolve a third-party module reference to its exact pinned version "
                "and on-disk location for the current workspace. "
                "Use this BEFORE reading any dependency source — it gives you the "
                "canonical version string you must include in any CodeCitation. "
                "Handles Go replace directives, Python editable installs, and "
                "Maven/Gradle relocation transparently."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "module_ref": {
                        "type": "string",
                        "description": (
                            "Canonical module path as it appears in the lock file, e.g. "
                            "'bitbucket.org/acme-backend/events-kafka-go' (Go), "
                            "'requests' (Python), or 'com.example:my-lib' (Java)."
                        ),
                    },
                },
                "required": ["module_ref"],
            },
        },
    },
    "read_dependency_source": {
        "type": "function",
        "function": {
            "name": "read_dependency_source",
            "description": (
                "Read a specific source file from a third-party dependency. "
                "Always call resolve_dependency first to get the correct version. "
                "Returns file content (capped at 50 KB) with a content_hash you "
                "must copy verbatim into any CodeCitation that references this file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "module_ref": {
                        "type": "string",
                        "description": "Canonical module path (same as in resolve_dependency).",
                    },
                    "relpath": {
                        "type": "string",
                        "description": (
                            "Relative path inside the module's source directory, e.g. "
                            "'producer/producer.go' or 'src/main/java/Foo.java'. "
                            "Must not start with '/' or contain '..'."
                        ),
                    },
                },
                "required": ["module_ref", "relpath"],
            },
        },
    },
    "list_dependency_files": {
        "type": "function",
        "function": {
            "name": "list_dependency_files",
            "description": (
                "List source files inside a third-party dependency (up to 500 results). "
                "Use this to discover which files to read, especially when the module "
                "structure is unfamiliar. Supports glob patterns."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "module_ref": {
                        "type": "string",
                        "description": "Canonical module path.",
                    },
                    "glob": {
                        "type": "string",
                        "description": (
                            "Glob pattern to filter results, e.g. '**/*.go', '*.py', "
                            "'src/**/*.java'. Default: '**/*' (all files)."
                        ),
                        "default": "**/*",
                    },
                },
                "required": ["module_ref"],
            },
        },
    },
    "get_binary_api_citation": {
        "type": "function",
        "function": {
            "name": "get_binary_api_citation",
            "description": (
                "Inspect a Java class inside a binary-only dependency jar using javap. "
                "Returns BinaryApiCitation entries for every method in the class — "
                "use this when read_dependency_source fails because source is unavailable. "
                "Requires javap on PATH and the binary jar in ~/.m2 or ~/.gradle/caches."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "module_ref": {
                        "type": "string",
                        "description": (
                            "Maven coordinates of the dependency, e.g. "
                            "'com.example:my-lib' or 'com.google.guava:guava'."
                        ),
                    },
                    "class_name": {
                        "type": "string",
                        "description": (
                            "Fully qualified Java class name to inspect, e.g. "
                            "'com.example.MyClass' or 'org.springframework.web.client.RestTemplate'."
                        ),
                    },
                },
                "required": ["module_ref", "class_name"],
            },
        },
    },
    "read_local_file": {
        "type": "function",
        "function": {
            "name": "read_local_file",
            "description": (
                "Read the text content of a local file by absolute path. "
                "Use this when the task or user references a file path on the local "
                "filesystem (e.g. /Users/.../file.md). "
                "Returns the file content as a string (capped at 200 KB). "
                "Use offset + limit for pagination on large files."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path to the file.",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Line number to start reading from (0-based, optional).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of lines to return (optional).",
                    },
                },
                "required": ["path"],
            },
        },
    },
    "list_local_dir": {
        "type": "function",
        "function": {
            "name": "list_local_dir",
            "description": (
                "List files and subdirectories under a local directory path. "
                "Use this to explore the structure of a local repo or folder before "
                "reading specific files. Hidden dirs (.git, node_modules) are skipped."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path to the directory.",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "How many levels deep to recurse (default 2).",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "Optional glob pattern to filter results (e.g. '*.java', '*.md').",
                    },
                },
                "required": ["path"],
            },
        },
    },
    "locate_repo": {
        "type": "function",
        "function": {
            "name": "locate_repo",
            "description": (
                "Find a service/library's source repository already checked out on "
                "this machine. Scans the configured developer roots for a git repo "
                "whose directory name matches. Use this FIRST when the task refers to "
                "a service or repo by name and you need its code for context — before "
                "asking the user or cloning. Returns a list of matching absolute paths."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Repo name (e.g. 'device-service') or 'owner/name'.",
                    },
                },
                "required": ["name"],
            },
        },
    },
    "clone_if_missing": {
        "type": "function",
        "function": {
            "name": "clone_if_missing",
            "description": (
                "Get a repo's source locally: returns the path if locate_repo already "
                "finds it on disk, otherwise clones it (shallow) from the configured "
                "GitHub org into the repo cache and returns that path. Use when you "
                "need a service's code and locate_repo found nothing. Takes a repo "
                "NAME or 'owner/name' only — never a raw URL or filesystem path."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Repo name (e.g. 'device-service') or 'owner/name'.",
                    },
                },
                "required": ["name"],
            },
        },
    },
    "write_local_file": {
        "type": "function",
        "function": {
            "name": "write_local_file",
            "description": (
                "Write text content to a file at an absolute path on the local filesystem. "
                "Creates the file (and any missing parent directories) if it does not exist, "
                "or overwrites it if it does. "
                "Use this when the task asks you to save, write, or produce a file at a "
                "specific local path (e.g. /Users/.../report.md)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute path to the file to write.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Text content to write to the file.",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    "ask_user": {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": (
                "Ask a clarifying question. It is answered by the team's tech lead "
                "when it is an implementation choice, and by the human owner only "
                "when it is human-owned; if no human is available you are told to "
                "proceed conservatively. This is a LAST RESORT, so use it sparingly. Before calling it you MUST have already tried to "
                "answer the question yourself from available context: local files/repos "
                "(read_local_file, list_local_dir, workspace tools), GitHub "
                "(fetch_github_issue/pr, search_github_repos), and the public web "
                "(fetch_url, web_search). Only ask the user about things a human "
                "genuinely owns and you cannot discover: product/scope decisions "
                "(\"did you mean X or Y\"), credentials or private access, or approval "
                "for an irreversible/destructive action. Do NOT ask for facts, docs, or "
                "code you could look up. Returns the answer in 'answer' and who gave it in 'answered_by'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "The question to ask the user.",
                    },
                    "choices": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of suggested answers shown as clickable options in the UI.",
                    },
                    "default": {
                        "type": "string",
                        "description": "Value to use if the user doesn't respond within the timeout. If omitted, returns empty string on timeout.",
                    },
                },
                "required": ["question"],
            },
        },
    },
}

# ---------------------------------------------------------------------------
# Backwards-compatible aliases (agents that still import these directly)
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS = [
    TOOL_REGISTRY["fetch_github_issue"],
    TOOL_REGISTRY["fetch_github_pr"],
    TOOL_REGISTRY["fetch_url"],
    TOOL_REGISTRY["search_github_repos"],
]

RESEARCH_TOOL_DEFINITIONS = [
    TOOL_REGISTRY["fetch_youtube_transcript"],
    TOOL_REGISTRY["fetch_rss_feed"],
    TOOL_REGISTRY["summarize_url"],
]



# Module-cache root prefixes that agents must not access directly.
# Calls to fetch_url / workspace reads pointing here are blocked and the
# agent is redirected to the resolve_dependency / read_dependency_source tools.
_MODULE_CACHE_PREFIXES = (
    # Go
    os.path.expanduser("~/go/pkg/mod"),
    os.path.expandvars("$GOPATH/pkg/mod"),
    # Python
    "site-packages",
    "dist-packages",
    # Java
    os.path.expanduser("~/.m2"),
    os.path.expanduser("~/.gradle/caches"),
)


def _is_module_cache_path(path: str) -> bool:
    """True when *path* points inside a known module-cache root."""
    norm = os.path.normpath(path)
    for prefix in _MODULE_CACHE_PREFIXES:
        if norm.startswith(os.path.normpath(prefix)):
            return True
        # handle substring match for site-packages / dist-packages
        if prefix in norm:
            return True
    return False


class ToolRunner:
    def __init__(self, extra_tools: list = None, allowed_tools: list[str] = None,
                 workspace: "Path | None" = None):
        """
        allowed_tools: if provided, only these tool names are exposed via
                       `definitions` and `execute`. Calls to disallowed tools
                       raise CapabilityViolation instead of silently erroring.
        extra_tools:   legacy parameter — additional raw tool definition dicts
                       appended to `definitions`. Ignored when allowed_tools is set.
        workspace:     optional workspace Path; required for dependency resolver tools.
        """
        self._allowed_tools = allowed_tools  # None = all tools (legacy mode)
        self._extra_tools = extra_tools or []
        self._workspace = workspace

    @property
    def definitions(self) -> list:
        if self._allowed_tools is not None:
            return [TOOL_REGISTRY[n] for n in self._allowed_tools if n in TOOL_REGISTRY]
        return TOOL_DEFINITIONS + self._extra_tools

    def execute(self, name: str, args: dict) -> dict:
        if self._allowed_tools is not None and name not in self._allowed_tools:
            from utils.capabilities import CapabilityViolation
            raise CapabilityViolation("agent", "use_tool", name)
        try:
            if name == "fetch_github_issue":
                return self._fetch_github_issue(args["repo"], args["number"])
            elif name == "fetch_github_pr":
                return self._fetch_github_pr(args["repo"], args["number"])
            elif name == "fetch_pr_diff":
                return {"diff": self.fetch_pr_diff(args["repo"], args["number"])}
            elif name == "post_pr_review":
                return self.post_pr_review(
                    args["repo"], args["number"], args["body"],
                    args.get("verdict", "comment"),
                )
            elif name == "fetch_url":
                return self._fetch_url(args["url"], args.get("start", 0), args.get("max_chars"),
                                       bool(args.get("include_links")))
            elif name == "search_github_repos":
                return self._search_github_repos(args["query"])
            elif name == "fetch_youtube_transcript":
                return self._fetch_youtube_transcript(args["url_or_id"])
            elif name == "fetch_rss_feed":
                return self._fetch_rss_feed(args["feed_url"], args.get("max_items", 10))
            elif name == "summarize_url":
                return self._fetch_url(args["url"], args.get("start", 0))
            elif name == "web_search":
                return self._web_search(args["query"], args.get("max_results"))
            elif name == "resolve_dependency":
                return self._resolve_dependency(args["module_ref"])
            elif name == "read_dependency_source":
                return self._read_dependency_source(
                    args["module_ref"], args["relpath"]
                )
            elif name == "list_dependency_files":
                return self._list_dependency_files(
                    args["module_ref"], args.get("glob", "**/*")
                )
            elif name == "get_binary_api_citation":
                return self._get_binary_api_citation(
                    args["module_ref"], args["class_name"]
                )
            elif name == "read_local_file":
                return self._read_local_file(
                    args["path"], args.get("offset"), args.get("limit")
                )
            elif name == "list_local_dir":
                return self._list_local_dir(
                    args["path"], args.get("max_depth", 2), args.get("pattern")
                )
            elif name == "locate_repo":
                return self._locate_repo(args["name"])
            elif name == "clone_if_missing":
                return self._clone_if_missing(args["name"])
            elif name == "write_local_file":
                return self._write_local_file(args["path"], args["content"])
            elif name == "ask_user":
                return self._ask_user(args)
            else:
                return {"error": f"Unknown tool: {name}"}
        except Exception as e:
            logger.warning(f"Tool {name} failed: {e}")
            return {"error": str(e)}

    def _fetch_github_issue(self, repo: str, number: int) -> dict:
        return get_github_client().get_issue(repo, number)

    def _fetch_github_pr(self, repo: str, number: int) -> dict:
        return get_github_client().get_pr(repo, number)

    def _fetch_url(self, url: str, start: int = 0, max_chars: int | None = None,
                   include_links: bool = False) -> dict:
        """Text of a page. HTML comes without markup, scripts and menus.

        max_chars=0 returns the whole page."""
        max_chars = PAGE_CHARS if max_chars is None else max_chars
        start = max(0, int(start or 0))
        scheme = url.split(":", 1)[0].lower() if ":" in url else ""
        if scheme in ("file", "ftp", "ftps") or url.startswith("/") or url.startswith("~"):
            return {
                "error": (
                    f"fetch_url is for HTTP/HTTPS only — {scheme or 'local-path'} "
                    f"URLs are not supported. To read a local file use the "
                    f"read_local_file tool (absolute path). To inspect files in the "
                    f"task workspace use read_workspace_file or run_workspace_command."
                ),
            }
        if scheme not in ("http", "https"):
            return {"error": f"fetch_url: unsupported URL scheme {scheme!r}"}

        # Route GitHub URLs through the unified client so identity is honoured.
        content_type = ""
        if _is_github_url(url):
            text = get_github_client().get_url(url)["content"]
        else:
            req = urllib.request.Request(url, headers={"User-Agent": "ai-agent/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                content_type = resp.headers.get_content_type()
                if content_type.startswith(("image/", "audio/", "video/")) or content_type in (
                        "application/pdf", "application/zip", "application/octet-stream"):
                    return {"error": f"fetch_url: {url} is not text ({content_type})"}
                text = resp.read(_PAGE_MAX_BYTES).decode(
                    resp.headers.get_content_charset() or "utf-8", errors="replace")

        links = []
        if is_html(content_type, text):
            text, links = read_html(text, url)
        end = start + max_chars if max_chars else len(text)
        out = {"url": url, "content": text[start:end]}
        if end < len(text):
            out.update(truncated=True, next_start=end, total_chars=len(text))
        if include_links:
            out["links"] = links
        return out

    def _search_github_repos(self, query: str) -> dict:
        return get_github_client().search_repos(query)

    def fetch_pr_diff(self, repo: str, number: int) -> str:
        """Return the unified diff of a GitHub PR (capped at 20 KB)."""
        return get_github_client().get_pr_diff(repo, number)

    def post_pr_review(self, repo: str, number: int, body: str, verdict: str = "comment") -> dict:
        """Post a review on a GitHub PR. verdict: 'approve' | 'request-changes' | 'comment'"""
        return get_github_client().post_pr_review(repo, number, body, verdict)

    def _fetch_youtube_transcript(self, url_or_id: str) -> dict:
        import re as _re
        vid_id = url_or_id
        m = _re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", url_or_id)
        if m:
            vid_id = m.group(1)

        try:
            from youtube_transcript_api import YouTubeTranscriptApi
            transcript = YouTubeTranscriptApi.get_transcript(vid_id)
            text = " ".join(t["text"] for t in transcript)
            return {"video_id": vid_id, "transcript": text[:8000]}
        except ImportError:
            return {"error": "youtube-transcript-api not installed. Run: pip install youtube-transcript-api"}
        except Exception as e:
            logger.warning(f"Transcript fetch failed for {vid_id}: {e}")
            fallback_url = f"https://www.youtube.com/watch?v={vid_id}"
            try:
                return self._fetch_url(fallback_url)
            except Exception:
                return {"error": str(e)}

    def _fetch_rss_feed(self, feed_url: str, max_items: int = 10) -> dict:
        try:
            import feedparser
        except ImportError:
            return {"error": "feedparser not installed. Run: pip install feedparser"}
        feed = feedparser.parse(feed_url)
        items = []
        for entry in feed.entries[:max_items]:
            items.append({
                "title": entry.get("title", ""),
                "link": entry.get("link", ""),
                "summary": entry.get("summary", "")[:500],
                "published": entry.get("published", ""),
            })
        return {
            "feed_title": feed.feed.get("title", ""),
            "feed_url": feed_url,
            "items": items,
        }

    def _web_search(self, query: str, max_results: int | None = None) -> dict:
        """Public web search. Default backend: keyless DuckDuckGo HTML endpoint.

        Returns {"query", "results": [{title, url, snippet}], "count"}.
        Parsing failures degrade to an explicit error rather than raising, so
        the calling agent can adapt (retry, fall back to a known URL, etc.).
        """
        import re as _re
        import html as _html
        from urllib.parse import quote_plus, unquote
        from config import WEB_SEARCH_PROVIDER, WEB_SEARCH_MAX_RESULTS

        query = (query or "").strip()
        if not query:
            return {"query": query, "results": [], "error": "empty query"}
        n = int(max_results) if max_results else WEB_SEARCH_MAX_RESULTS

        provider = (WEB_SEARCH_PROVIDER or "duckduckgo").lower()
        if provider != "duckduckgo":
            return {
                "query": query, "results": [],
                "error": f"unsupported WEB_SEARCH_PROVIDER {provider!r}",
            }

        url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) ai-agent/1.0"
            )
        }
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read().decode(errors="replace")
        except Exception as e:
            return {"query": query, "results": [], "error": f"search request failed: {e}"}

        def _clean(fragment: str) -> str:
            return _html.unescape(_re.sub(r"<[^>]+>", "", fragment)).strip()

        def _resolve(href: str) -> str:
            # DuckDuckGo wraps result links as /l/?uddg=<urlencoded-target>.
            if "uddg=" in href:
                raw = href.split("uddg=", 1)[1].split("&", 1)[0]
                return unquote(raw)
            if href.startswith("//"):
                return "https:" + href
            return href

        results: list[dict] = []
        for m in _re.finditer(
            r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            body, _re.S,
        ):
            results.append({
                "title": _clean(m.group(2)),
                "url": _resolve(m.group(1)),
                "snippet": "",
            })
            if len(results) >= n:
                break

        snippets = _re.findall(
            r'class="result__snippet"[^>]*>(.*?)</a>', body, _re.S
        )
        for i, snip in enumerate(snippets[: len(results)]):
            results[i]["snippet"] = _clean(snip)[:400]

        if not results:
            return {
                "query": query, "results": [],
                "error": "no results parsed from provider response",
            }
        return {"query": query, "results": results, "count": len(results)}

    # ------------------------------------------------------------------
    # Dependency resolver tools
    # ------------------------------------------------------------------

    def _require_workspace(self) -> Path:
        if self._workspace is None:
            raise RuntimeError(
                "Dependency resolver tools require a workspace path. "
                "The ToolRunner was not initialised with one."
            )
        return self._workspace

    def _resolve_dependency(self, module_ref: str) -> dict:
        from utils.dependency_resolver import resolve_dependency
        workspace = self._require_workspace()
        mod = resolve_dependency(workspace, module_ref)
        return {
            "canonical_path": mod.canonical_path,
            "effective_path": mod.effective_path,
            "version": mod.version,
            "replace_chain": mod.replace_chain,
            "is_source_available": mod.is_source_available,
            "manifest_hash": mod.manifest_hash,
        }

    def _read_dependency_source(self, module_ref: str, relpath: str) -> dict:
        from utils.dependency_resolver import read_dependency_source
        workspace = self._require_workspace()
        rf = read_dependency_source(workspace, module_ref, relpath)
        return {
            "module": rf.module.canonical_path,
            "version": rf.module.version,
            "relpath": rf.relpath,
            "content": rf.content,
            "content_hash": rf.content_hash,
            "line_count": rf.line_count,
            "truncated": rf.truncated,
        }

    def _list_dependency_files(self, module_ref: str, glob: str = "**/*") -> dict:
        from utils.dependency_resolver import list_dependency_files
        workspace = self._require_workspace()
        files = list_dependency_files(workspace, module_ref, glob)
        return {"module": module_ref, "files": files, "count": len(files)}

    def _get_binary_api_citation(self, module_ref: str, class_name: str) -> dict:
        from utils.dependency_resolver import get_binary_api_citation
        workspace = self._require_workspace()
        citations = get_binary_api_citation(workspace, module_ref, class_name)
        return {
            "module": module_ref,
            "class_name": class_name,
            "citations": [
                {
                    "module": c.module,
                    "resolved_version": c.resolved_version,
                    "class_name": c.class_name,
                    "method_signature": c.method_signature,
                    "signature_hash": c.signature_hash,
                }
                for c in citations
            ],
            "count": len(citations),
        }

    # ------------------------------------------------------------------
    # Local filesystem tools
    # ------------------------------------------------------------------

    _LOCAL_FS_SKIP_DIRS = frozenset({
        ".git", "node_modules", ".idea", "__pycache__", ".gradle",
        ".tox", ".venv", "venv", "env", ".mypy_cache", "dist", "build",
        "target",  # Java/Maven/Gradle output
    })
    _LOCAL_FS_MAX_BYTES = 200 * 1024  # 200 KB

    def _read_local_file(self, path: str, offset: int | None, limit: int | None) -> dict:
        p = Path(path)
        if not p.is_absolute():
            return {"error": f"read_local_file requires an absolute path, got: {path!r}"}
        if not p.exists():
            return {"error": f"File not found: {path}"}
        if not p.is_file():
            return {"error": f"Path is not a file: {path}"}
        try:
            raw = p.read_bytes()
            truncated = len(raw) > self._LOCAL_FS_MAX_BYTES
            if truncated:
                raw = raw[: self._LOCAL_FS_MAX_BYTES]
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines(keepends=True)
            total_lines = len(lines)
            if offset:
                lines = lines[offset:]
            if limit:
                lines = lines[:limit]
            return {
                "content": "".join(lines),
                "total_lines": total_lines,
                "truncated": truncated,
            }
        except Exception as e:
            return {"error": str(e)}

    def _list_local_dir(self, path: str, max_depth: int = 2, pattern: str | None = None) -> dict:
        import fnmatch
        p = Path(path)
        if not p.is_absolute():
            return {"error": f"list_local_dir requires an absolute path, got: {path!r}"}
        if not p.exists():
            return {"error": f"Directory not found: {path}"}
        if not p.is_dir():
            return {"error": f"Path is not a directory: {path}"}

        entries = []
        _cap = 500

        def _walk(current: Path, depth: int):
            if depth > max_depth or len(entries) >= _cap:
                return
            try:
                children = sorted(current.iterdir(), key=lambda x: (x.is_file(), x.name))
            except PermissionError:
                return
            for child in children:
                if len(entries) >= _cap:
                    break
                if child.is_dir() and child.name in self._LOCAL_FS_SKIP_DIRS:
                    continue
                rel = str(child.relative_to(p))
                kind = "file" if child.is_file() else "dir"
                if pattern and child.is_file() and not fnmatch.fnmatch(child.name, pattern):
                    pass
                else:
                    entries.append({"path": rel, "type": kind})
                if child.is_dir():
                    _walk(child, depth + 1)

        _walk(p, 1)
        return {"base": path, "entries": entries, "count": len(entries), "capped": len(entries) >= _cap}

    @staticmethod
    def _write_allowlist() -> list[str]:
        """Roots write_local_file may write into (realpath'd)."""
        import tempfile
        from config import (
            DEV_ROOTS, REPO_CACHE_DIR, WORKSPACE_DIR, LOCAL_WRITE_EXTRA_ROOTS,
        )
        roots = list(DEV_ROOTS) + list(LOCAL_WRITE_EXTRA_ROOTS) + [
            os.path.realpath(REPO_CACHE_DIR),
            os.path.realpath(WORKSPACE_DIR),
            os.path.realpath(tempfile.gettempdir()),
        ]
        # De-dupe while preserving order.
        seen: set[str] = set()
        out: list[str] = []
        for r in roots:
            if r and r not in seen:
                seen.add(r)
                out.append(r)
        return out

    def _write_local_file(self, path: str, content: str) -> dict:
        p = Path(path)
        if not p.is_absolute():
            return {"error": f"write_local_file requires an absolute path, got: {path!r}"}
        # Path allowlist: autonomous writes must stay inside known dev roots /
        # workspace / repo cache / temp — never ~/.ssh, /etc, credential stores.
        real = os.path.realpath(str(p))
        allow = self._write_allowlist()
        if not any(real == root or real.startswith(root + os.sep) for root in allow):
            return {
                "error": (
                    f"write_local_file: path {path!r} is outside the allowed write "
                    f"roots. Allowed roots come from DEV_ROOTS, the workspace, the "
                    f"repo cache, and the temp dir. To permit another location, add "
                    f"it to the LOCAL_WRITE_EXTRA_ROOTS env var."
                ),
            }
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            return {"written": path, "bytes": len(content.encode("utf-8"))}
        except Exception as e:
            return {"error": str(e)}

    # ------------------------------------------------------------------
    # Repo discovery tools (Workstream C)
    # ------------------------------------------------------------------

    def _locate_repo(self, name: str) -> dict:
        """Scan DEV_ROOTS for a git repo whose directory name matches *name*."""
        from config import DEV_ROOTS, BASE_DIR

        leaf = (name or "").strip().rstrip("/").split("/")[-1]
        if leaf.endswith(".git"):
            leaf = leaf[:-4]
        if not leaf:
            return {"query": name, "matches": [], "error": "empty repo name"}
        leaf_l = leaf.lower()
        base_real = os.path.realpath(BASE_DIR)

        exact: list[str] = []
        partial: list[str] = []
        scanned = 0
        _CAP = 8000

        for root in DEV_ROOTS:
            if not os.path.isdir(root):
                continue
            for dirpath, dirnames, _files in os.walk(root):
                scanned += 1
                if scanned > _CAP:
                    break
                # Prune noise dirs from traversal (also drops '.git' descent).
                dirnames[:] = [d for d in dirnames
                               if d not in self._LOCAL_FS_SKIP_DIRS]
                rel = os.path.relpath(dirpath, root)
                if rel != "." and rel.count(os.sep) >= 4:
                    dirnames[:] = []
                    continue
                if os.path.isdir(os.path.join(dirpath, ".git")):
                    dirnames[:] = []  # a repo — don't descend into it
                    real = os.path.realpath(dirpath)
                    if real == base_real or real.startswith(base_real + os.sep):
                        continue  # never surface the agents' own tree
                    base = os.path.basename(dirpath).lower()
                    if base == leaf_l:
                        exact.append(dirpath)
                    elif leaf_l in base:
                        partial.append(dirpath)

        matches = exact or partial
        return {
            "query": name,
            "matches": matches,
            "count": len(matches),
            "match_kind": "exact" if exact else ("partial" if partial else "none"),
        }

    def _clone_if_missing(self, name: str) -> dict:
        """Return a local path for *name*, cloning from the configured org if needed."""
        from config import REPO_CACHE_DIR

        raw = (name or "").strip()
        if not raw:
            return {"error": "empty repo name"}
        # Guard: this tool takes a repo NAME or owner/name — not a URL or path.
        if ("://" in raw or raw.startswith("git@")
                or raw.startswith("/") or raw.startswith("~")):
            return {
                "error": (
                    "clone_if_missing takes a repo name or 'owner/name', not a URL "
                    "or filesystem path. Cloning is restricted to the configured "
                    "GitHub org."
                ),
            }

        found = self._locate_repo(raw)
        if found.get("matches"):
            return {"path": found["matches"][0], "cloned": False, "source": "local"}

        client = get_github_client()
        resolved = client.resolve_repo(raw)  # prepends GITHUB_ORG when no slash
        if "/" not in resolved:
            return {
                "error": (
                    f"cannot resolve {raw!r} to 'owner/name' — set GITHUB_ORG or pass "
                    f"an explicit 'owner/name'."
                ),
            }

        leaf = resolved.split("/")[-1]
        dest = os.path.join(REPO_CACHE_DIR, leaf)
        if os.path.isdir(os.path.join(dest, ".git")):
            return {"path": dest, "cloned": False, "source": "cache", "repo": resolved}
        try:
            os.makedirs(REPO_CACHE_DIR, exist_ok=True)
            client.clone_repo(resolved, dest)
        except Exception as e:
            return {"error": f"clone failed for {resolved}: {e}"}
        return {"path": dest, "cloned": True, "source": "github", "repo": resolved}

    def _ask_user(self, args: dict) -> dict:
        """Answer an agent's question: tech lead first, a human only if needed.

        Used to look for task/DB context only in ``current_task_local_tools``,
        which is set just for stages using local MCP servers, so almost every
        call silently returned the default. It now uses the stage context every
        pipeline stage has, and follows AUTONOMY_LEVEL:

        - supervised: ask the human (blocking) when one is reachable;
        - autonomous / unattended: the tech-lead decider answers unless the
          question is human-owned; a human-owned question goes to a reachable
          human, otherwise the agent is told to proceed conservatively.
        """
        from utils.llm_client import current_agent, current_task_local_tools
        from utils.clarification_gate import request_clarification
        from utils.stage_context import get_stage
        from utils import decider

        stage = get_stage()
        local = current_task_local_tools.get() or {}
        task_id = (stage.task_id if stage else "") or local.get("task_id", "unknown")
        agent = (stage.agent if stage else "") or current_agent.get() or "agent"
        db = (stage.db if stage else None) or local.get("db")

        question = args.get("question", "")
        choices = args.get("choices", [])
        default = args.get("default", None)

        if db is None:
            return {"answer": default or "", "error": "no_db_context"}

        level = decider.autonomy_level()
        if level != "supervised":
            task = db.get_task(task_id) or {"task_id": task_id}
            d = decider.decide(task, question, f"choices offered: {choices}", stage=agent)
            decider.record(db, task_id, kind="ask_user", stage=agent,
                           question=question, decision=d)
            if d.answered:
                return {"answer": d.answer, "answered_by": "tech_lead",
                        "assumption": d.assumption,
                        "note": "Decided autonomously; state this assumption in your summary."}

        from utils.approval_gate import _approver_reachable
        if not _approver_reachable():
            return {
                "answer": default or "",
                "answered_by": "nobody",
                "note": ("No human is available right now. Do NOT take the action "
                         "this question was about. Proceed with the most "
                         "conservative reasonable assumption and state it in your "
                         "final summary."),
            }
        answer = request_clarification(task_id, agent, question, choices, default, db)
        return {"answer": answer if answer is not None else "", "answered_by": "human"}


# Module-level singleton — agents import this directly
tool_runner = ToolRunner()
