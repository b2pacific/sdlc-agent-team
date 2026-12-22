from __future__ import annotations
import json
import subprocess
import urllib.request
import urllib.error
from typing import Any


_GITHUB_HOSTS = frozenset([
    "github.com",
    "raw.githubusercontent.com",
    "api.github.com",
    "codeload.github.com",
])


def _is_github_url(url: str) -> bool:
    try:
        from urllib.parse import urlparse
        host = urlparse(url).hostname or ""
        return host in _GITHUB_HOSTS or host.endswith(".githubusercontent.com")
    except Exception:
        return False


class GitHubClient:
    def __init__(self, identity: str, token: str | None, org: str | None):
        self._identity = identity   # "user" | "bot"
        self._token = token
        self._org = org

    # ------------------------------------------------------------------
    # High-level methods
    # ------------------------------------------------------------------

    def resolve_repo(self, repo: str) -> str:
        if "/" not in repo and self._org:
            return f"{self._org}/{repo}"
        return repo

    def get_issue(self, repo: str, number: int) -> dict:
        resolved = self.resolve_repo(repo)
        data = self._gh_json(["issue", "view", str(number), "--repo", resolved,
                               "--json", "number,title,body,state,labels,comments"])
        for c in data.get("comments", []):
            c["body"] = c["body"][:500]
        return {"repo": resolved, **data}

    def list_newest_issues(self, repo: str, limit: int = 50) -> list[dict]:
        """Open issues and PRs, newest first."""
        repo = self.resolve_repo(repo)
        items = self._request(
            "GET", f"/repos/{repo}/issues?state=open&per_page={limit}&sort=created&direction=desc")
        if not isinstance(items, list):
            raise RuntimeError(f"unexpected response listing issues of {repo}: {str(items)[:200]}")
        return items

    def get_pr(self, repo: str, number: int) -> dict:
        resolved = self.resolve_repo(repo)
        data = self._gh_json(["pr", "view", str(number), "--repo", resolved,
                               "--json", "number,title,body,state,labels,reviews"])
        return {"repo": resolved, **data}

    def get_pr_diff(self, repo: str, number: int) -> str:
        resolved = self.resolve_repo(repo)
        diff = self._gh_text(["pr", "diff", str(number), "--repo", resolved])
        return diff[:20000]

    def search_repos(self, query: str) -> dict:
        data = self._gh_json(["search", "repos", query,
                               "--json", "fullName,description,url", "--limit", "5"])
        return {"results": data}

    def post_pr_review(self, repo: str, number: int, body: str, verdict: str = "comment") -> dict:
        resolved = self.resolve_repo(repo)
        flag_map = {
            "approve": "--approve",
            "request-changes": "--request-changes",
            "comment": "--comment",
        }
        flag = flag_map.get(verdict, "--comment")
        self._gh_text(["pr", "review", str(number), "--repo", resolved, flag, "--body", body])
        return {"posted": True, "repo": resolved, "pr": number, "verdict": verdict}

    def clone_repo(self, repo: str, dest: str, depth: int = 1) -> str:
        """Shallow-clone ``repo`` (short name or 'owner/name') into ``dest``.

        Uses `gh repo clone` so the configured identity/token is honoured.
        Returns the destination path. Raises on failure.
        """
        from config import CLONE_TIMEOUT
        resolved = self.resolve_repo(repo)
        args = ["repo", "clone", resolved, dest]
        if depth and depth > 0:
            args += ["--", "--depth", str(depth)]
        result = subprocess.run(
            ["gh"] + args,
            capture_output=True, text=True,
            env=self._build_gh_env(), timeout=CLONE_TIMEOUT,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        return dest

    def get_url(self, url: str) -> dict:
        """Fetch a GitHub URL using the configured identity."""
        content = self._request("GET", url)
        if isinstance(content, (dict, list)):
            return {"url": url, "content": json.dumps(content)[:8000]}
        return {"url": url, "content": str(content)[:8000]}

    # ------------------------------------------------------------------
    # Low-level dispatcher — all paths funnel through here
    # ------------------------------------------------------------------

    def _request(self, method: str, path_or_url: str, **kwargs) -> Any:
        if self._identity == "user":
            return self._request_via_gh_cli(method, path_or_url, **kwargs)
        return self._request_via_https(method, path_or_url, **kwargs)

    def _build_gh_env(self) -> dict:
        import os
        env = os.environ.copy()
        if self._identity == "user":
            env.pop("GH_TOKEN", None)
            env.pop("GITHUB_TOKEN", None)
        else:
            if self._token:
                env["GH_TOKEN"] = self._token
                env["GITHUB_TOKEN"] = self._token
        return env

    def _gh_json(self, args: list) -> Any:
        result = subprocess.run(
            ["gh"] + args,
            capture_output=True, text=True,
            env=self._build_gh_env(),
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        return json.loads(result.stdout)

    def _gh_text(self, args: list) -> str:
        result = subprocess.run(
            ["gh"] + args,
            capture_output=True, text=True,
            env=self._build_gh_env(),
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        return result.stdout

    def _request_via_gh_cli(self, method: str, path_or_url: str, **kwargs) -> Any:
        """Route through `gh api` so the user's keyring identity is used."""
        # gh api accepts full URLs or /repos/... paths
        result = subprocess.run(
            ["gh", "api", path_or_url],
            capture_output=True, text=True,
            env=self._build_gh_env(),
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip())
        try:
            return json.loads(result.stdout)
        except Exception:
            return result.stdout

    def _request_via_https(self, method: str, path_or_url: str, **kwargs) -> Any:
        """Direct HTTPS with bot token."""
        if not path_or_url.startswith("http"):
            path_or_url = f"https://api.github.com{path_or_url}"
        headers = {"User-Agent": "ai-agent/1.0", "Accept": "application/vnd.github+json"}
        if self._token:
            headers["Authorization"] = f"token {self._token}"
        req = urllib.request.Request(path_or_url, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode(errors="replace")
        try:
            return json.loads(body)
        except Exception:
            return body


_client: GitHubClient | None = None


def get_github_client() -> GitHubClient:
    global _client
    if _client is None:
        from config import GITHUB_TOKEN, GITHUB_ORG, GIT_IDENTITY
        _client = GitHubClient(GIT_IDENTITY, GITHUB_TOKEN, GITHUB_ORG)
    return _client
