from __future__ import annotations
"""
Content Creator Agent — drafts and optionally publishes content.

Reads user style guide + memory for style context.
Write-tools (post_tweet, post_linkedin, publish_blog) require approval.
Degrades gracefully if credentials are absent (saves draft instead).
"""
import json
import logging
import os
import re

from utils.llm_client import run_with_tools
from utils.model_router import model_for
from utils.result_types import ContentResult
from config import (
    STYLE_GUIDE_PATH, WORKSPACE_DIR, SANDBOX_MODE,
    TWITTER_API_KEY, TWITTER_API_SECRET, TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_SECRET,
    LINKEDIN_ACCESS_TOKEN, MEDIUM_TOKEN,
)

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a content creator assistant.

Your job is to:
1. Read the user's style guide (if available) and past style memories
2. Draft content in the user's voice
3. Save drafts to workspace
4. Optionally publish to platforms (with user approval)

Always call read_style_guide first, then query_style_memories, then draft.
For publishing: call post_tweet, post_linkedin, or publish_blog as appropriate.
Return a JSON result:
{
  "platform": "twitter|linkedin|medium|draft",
  "content_type": "tweet|post|article",
  "content": "...",
  "published_url": "",
  "draft_path": "",
  "summary": "..."
}
"""

CONTENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_style_guide",
            "description": "Read the user's style guide file.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_style_memories",
            "description": "Query past style memories from the Memory Agent.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keywords": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draft_content",
            "description": "Generate a content draft using the LLM.",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "style_hints": {"type": "string"},
                    "max_length": {"type": "integer", "default": 280},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_draft",
            "description": "Save a content draft to the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "filename": {"type": "string", "default": "draft.md"},
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "post_tweet",
            "description": "Post to Twitter/X. Requires approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Tweet text (max 280 chars)"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "post_linkedin",
            "description": "Post to LinkedIn. Requires approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "publish_blog",
            "description": "Publish a blog post to Medium. Requires approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "content": {"type": "string", "description": "Markdown content"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "content"],
            },
        },
    },
]


class ContentToolRunner:
    def __init__(self, task_id: str, db, memory_agent=None):
        self._task_id = task_id
        self._db = db
        self._memory_agent = memory_agent
        self._draft_content = ""
        self._draft_path = ""

    @property
    def definitions(self):
        return CONTENT_TOOLS

    def execute(self, name: str, args: dict) -> dict:
        try:
            if name == "read_style_guide":
                return self._read_style_guide()
            elif name == "query_style_memories":
                return self._query_style_memories(args.get("keywords", ["style", "tone", "writing"]))
            elif name == "draft_content":
                return self._draft_content_tool(args)
            elif name == "save_draft":
                return self._save_draft(args["content"], args.get("filename", "draft.md"))
            elif name == "post_tweet":
                return self._with_approval("post_tweet", args, self._exec_tweet, args)
            elif name == "post_linkedin":
                return self._with_approval("post_linkedin", args, self._exec_linkedin, args)
            elif name == "publish_blog":
                return self._with_approval("publish_blog", args, self._exec_blog, args)
            else:
                return {"error": f"Unknown tool: {name}"}
        except Exception as e:
            logger.warning(f"Content tool {name} failed: {e}")
            return {"error": str(e)}

    def _read_style_guide(self) -> dict:
        if os.path.exists(STYLE_GUIDE_PATH):
            with open(STYLE_GUIDE_PATH) as f:
                return {"style_guide": f.read()[:3000]}
        return {"style_guide": "No style guide found. Write in a clear, engaging, conversational tone."}

    def _query_style_memories(self, keywords: list) -> dict:
        if self._memory_agent:
            try:
                result = self._memory_agent.run(
                    action="query", keywords=keywords, limit=5
                )
                return {"memories": [m.content for m in result.memories]}
            except Exception as e:
                logger.warning(f"Style memory query failed: {e}")
        return {"memories": []}

    def _draft_content_tool(self, args: dict) -> dict:
        from utils.llm_client import call_llm
        from utils.model_router import model_for
        style_hints = args.get("style_hints", "")
        prompt = args["prompt"]
        max_length = args.get("max_length", 280)

        system = "You are a skilled content writer. Write engaging, authentic content."
        user = f"Write content (max {max_length} chars): {prompt}"
        if style_hints:
            user = f"Style guide: {style_hints}\n\n{user}"

        content = call_llm(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            model=model_for("content"),
            agent="content",
        ) or ""
        self._draft_content = content
        return {"content": content}

    def _save_draft(self, content: str, filename: str = "draft.md") -> dict:
        workspace = os.path.join(WORKSPACE_DIR, self._task_id)
        os.makedirs(workspace, exist_ok=True)
        path = os.path.join(workspace, filename)
        with open(path, "w") as f:
            f.write(content)
        self._draft_path = path
        return {"saved": True, "path": path}

    def _with_approval(self, action_type: str, args: dict, fn, fn_args: dict) -> dict:
        from utils.risk_checker import RiskViolation
        from utils.approval_gate import request_approval

        violation = RiskViolation(
            description=f"Content publish: {action_type}",
            rule_id=0,
            command=json.dumps(args, indent=2),
        )
        approved = request_approval(
            self._task_id, "content", violation, self._db,
            action_type=action_type, payload=args,
        )
        if not approved:
            # Save as draft instead
            content = args.get("text") or args.get("content", "")
            if content:
                self._save_draft(content)
            return {"status": "rejected_saved_as_draft", "draft_path": self._draft_path}
        return fn(fn_args)

    def _exec_tweet(self, args: dict) -> dict:
        if SANDBOX_MODE:
            return {"status": "posted_sandbox", "platform": "twitter", "text": args["text"]}
        if not all([TWITTER_API_KEY, TWITTER_API_SECRET,
                    TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_SECRET]):
            content = args["text"]
            self._save_draft(content, "tweet_draft.md")
            return {"status": "draft_saved", "platform": "twitter",
                    "draft_path": self._draft_path,
                    "message": "Twitter credentials not configured. Draft saved."}
        try:
            import tweepy
            auth = tweepy.OAuth1UserHandler(
                TWITTER_API_KEY, TWITTER_API_SECRET,
                TWITTER_ACCESS_TOKEN, TWITTER_ACCESS_SECRET,
            )
            api = tweepy.API(auth)
            tweet = api.update_status(args["text"])
            return {"status": "posted", "platform": "twitter",
                    "id": str(tweet.id), "text": args["text"]}
        except Exception as e:
            return {"error": str(e)}

    def _exec_linkedin(self, args: dict) -> dict:
        if SANDBOX_MODE:
            return {"status": "posted_sandbox", "platform": "linkedin", "text": args["text"]}
        if not LINKEDIN_ACCESS_TOKEN:
            content = args["text"]
            self._save_draft(content, "linkedin_draft.md")
            return {"status": "draft_saved", "platform": "linkedin",
                    "draft_path": self._draft_path,
                    "message": "LinkedIn credentials not configured. Draft saved."}
        # LinkedIn posting requires company page approval; save draft for now
        content = args["text"]
        self._save_draft(content, "linkedin_draft.md")
        return {"status": "draft_saved", "platform": "linkedin",
                "draft_path": self._draft_path,
                "message": "Draft saved. LinkedIn posting requires approved app — publish manually."}

    def _exec_blog(self, args: dict) -> dict:
        if SANDBOX_MODE:
            return {"status": "published_sandbox", "platform": "medium",
                    "title": args["title"]}
        if not MEDIUM_TOKEN:
            content = f"# {args['title']}\n\n{args['content']}"
            self._save_draft(content, "blog_draft.md")
            return {"status": "draft_saved", "platform": "medium",
                    "draft_path": self._draft_path,
                    "message": "Medium token not configured. Draft saved."}
        try:
            import urllib.request
            import urllib.error

            # Get user ID
            req = urllib.request.Request(
                "https://api.medium.com/v1/me",
                headers={"Authorization": f"Bearer {MEDIUM_TOKEN}",
                         "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                user_data = json.loads(resp.read())
            user_id = user_data["data"]["id"]

            # Create post
            payload = json.dumps({
                "title": args["title"],
                "contentFormat": "markdown",
                "content": args["content"],
                "tags": args.get("tags", []),
                "publishStatus": "draft",
            }).encode()
            post_req = urllib.request.Request(
                f"https://api.medium.com/v1/users/{user_id}/posts",
                data=payload,
                headers={"Authorization": f"Bearer {MEDIUM_TOKEN}",
                         "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(post_req, timeout=10) as resp:
                post_data = json.loads(resp.read())
            url = post_data["data"].get("url", "")
            return {"status": "published", "platform": "medium",
                    "title": args["title"], "published_url": url}
        except Exception as e:
            return {"error": str(e)}


class ContentAgent:
    def __init__(self, db=None, memory_agent=None):
        self._db = db
        self._memory_agent = memory_agent

    def run(self, task: dict, context: dict = None) -> ContentResult:
        task_id = task.get("task_id", "unknown")
        description = task.get("description", "")
        ctx = context or {}
        db = self._db or ctx.get("db")
        memory_agent = ctx.get("memory_agent") or self._memory_agent

        tool_runner = ContentToolRunner(task_id, db, memory_agent)

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": description},
        ]

        try:
            raw = run_with_tools(messages, tool_runner.definitions, tool_runner, model=model_for("content"), agent="content")
        except Exception as e:
            logger.error(f"Content agent failed for {task_id}: {e}")
            return ContentResult(summary=f"Error: {e}",
                                 platform="draft",
                                 draft_path=tool_runner._draft_path)

        # Parse JSON result
        try:
            cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip())
            cleaned = re.sub(r"\s*```$", "", cleaned)
            data = json.loads(cleaned)
            return ContentResult(
                platform=data.get("platform", "draft"),
                content_type=data.get("content_type", ""),
                content=data.get("content", ""),
                published_url=data.get("published_url", ""),
                draft_path=data.get("draft_path", tool_runner._draft_path),
                summary=data.get("summary", raw[:200]),
            )
        except Exception:
            return ContentResult(
                platform="draft",
                content=tool_runner._draft_content,
                draft_path=tool_runner._draft_path,
                summary=raw[:200],
            )
