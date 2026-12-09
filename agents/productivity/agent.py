from __future__ import annotations
"""
Productivity Agent — manages Gmail and Google Calendar via natural language.

Uses run_with_tools() pattern. Write-tools (send_email, create_event, etc.)
gate on approval before executing.
"""
import json
import logging

from utils.llm_client import run_with_tools
from utils.model_router import model_for
from utils.result_types import ProductivityResult

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are a productivity assistant that manages email and calendar.

You have access to tools to read emails, draft and send emails, and manage calendar events.
For any write action (send_email, reply_email, create_event, update_event, delete_event),
you MUST call request_approval first and only proceed if it returns approved=true.

Always summarise what you did at the end. Return a JSON object in this format:
{
  "actions_taken": [{"action": "...", "detail": "...", "status": "..."}],
  "summary": "...",
  "data": {}
}
"""

PRODUCTIVITY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_emails",
            "description": "Search/fetch inbox emails.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Gmail search query (e.g. 'from:alice is:unread')"},
                    "max_results": {"type": "integer", "default": 10},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_email",
            "description": "Read the full body of an email by ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "string"},
                },
                "required": ["message_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draft_email",
            "description": "Compose and save an email draft (not sent).",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string"},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                },
                "required": ["to", "subject", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_email",
            "description": "Send an email. Requires approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string"},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                },
                "required": ["to", "subject", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reply_email",
            "description": "Reply to an email thread. Requires approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "to": {"type": "string"},
                    "body": {"type": "string"},
                    "subject": {"type": "string"},
                },
                "required": ["thread_id", "to", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_events",
            "description": "List upcoming calendar events.",
            "parameters": {
                "type": "object",
                "properties": {
                    "time_min": {"type": "string", "description": "ISO8601 start time"},
                    "time_max": {"type": "string", "description": "ISO8601 end time"},
                    "max_results": {"type": "integer", "default": 10},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_event",
            "description": "Get details of a specific calendar event.",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string"},
                },
                "required": ["event_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_event",
            "description": "Create a new calendar event. Requires approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "start": {"type": "string", "description": "ISO8601 datetime"},
                    "end": {"type": "string", "description": "ISO8601 datetime"},
                    "description": {"type": "string"},
                    "attendees": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["summary", "start", "end"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_event",
            "description": "Update an existing calendar event. Requires approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string"},
                    "summary": {"type": "string"},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "description": {"type": "string"},
                    "attendees": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["event_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_event",
            "description": "Delete a calendar event. Requires approval.",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string"},
                },
                "required": ["event_id"],
            },
        },
    },
]


class ProductivityToolRunner:
    """Tool runner for the productivity agent — wraps Gmail and Calendar wrappers."""

    def __init__(self, task_id: str, db):
        self._task_id = task_id
        self._db = db

    @property
    def definitions(self):
        return PRODUCTIVITY_TOOLS

    def execute(self, name: str, args: dict) -> dict:
        try:
            # Read-only tools — execute directly
            if name == "list_emails":
                from utils.google_gmail import list_emails
                return list_emails(
                    query=args.get("query", ""),
                    max_results=args.get("max_results", 10),
                )
            elif name == "read_email":
                from utils.google_gmail import read_email
                return read_email(args["message_id"])
            elif name == "draft_email":
                from utils.google_gmail import draft_email
                return draft_email(args["to"], args["subject"], args["body"])
            elif name == "list_events":
                from utils.google_calendar import list_events
                return list_events(
                    time_min=args.get("time_min"),
                    time_max=args.get("time_max"),
                    max_results=args.get("max_results", 10),
                )
            elif name == "get_event":
                from utils.google_calendar import get_event
                return get_event(args["event_id"])

            # Write tools — require approval
            elif name == "send_email":
                return self._with_approval(name, args, self._exec_send_email, args)
            elif name == "reply_email":
                return self._with_approval(name, args, self._exec_reply_email, args)
            elif name == "create_event":
                return self._with_approval(name, args, self._exec_create_event, args)
            elif name == "update_event":
                return self._with_approval(name, args, self._exec_update_event, args)
            elif name == "delete_event":
                return self._with_approval(name, args, self._exec_delete_event, args)
            else:
                return {"error": f"Unknown tool: {name}"}
        except Exception as e:
            logger.warning(f"Productivity tool {name} failed: {e}")
            return {"error": str(e)}

    def _with_approval(self, action_type: str, args: dict, fn, fn_args: dict) -> dict:
        from utils.risk_checker import RiskViolation
        from utils.approval_gate import request_approval

        violation = RiskViolation(
            description=f"Productivity action: {action_type}",
            rule_id=0,
            command=json.dumps(args, indent=2),
        )
        approved = request_approval(
            self._task_id, "productivity", violation, self._db,
            action_type=action_type, payload=args,
        )
        if not approved:
            return {"status": "rejected", "action": action_type}
        return fn(fn_args)

    def _exec_send_email(self, args):
        from utils.google_gmail import send_email
        return send_email(args["to"], args["subject"], args["body"])

    def _exec_reply_email(self, args):
        from utils.google_gmail import reply_email
        return reply_email(args["thread_id"], args["to"], args["body"],
                           args.get("subject", ""))

    def _exec_create_event(self, args):
        from utils.google_calendar import create_event
        return create_event(
            args["summary"], args["start"], args["end"],
            args.get("description", ""),
            args.get("attendees", []),
        )

    def _exec_update_event(self, args):
        from utils.google_calendar import update_event
        return update_event(
            args["event_id"],
            summary=args.get("summary"),
            start=args.get("start"),
            end=args.get("end"),
            description=args.get("description"),
            attendees=args.get("attendees"),
        )

    def _exec_delete_event(self, args):
        from utils.google_calendar import delete_event
        return delete_event(args["event_id"])


class ProductivityAgent:
    def __init__(self, db=None):
        self._db = db

    def run(self, task: dict, context: dict = None) -> ProductivityResult:
        task_id = task.get("task_id", "unknown")
        description = task.get("description", "")

        # db can come from constructor (orchestrator) or context
        db = self._db or (context or {}).get("db")

        tool_runner = ProductivityToolRunner(task_id, db)

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": description},
        ]

        try:
            raw = run_with_tools(messages, tool_runner.definitions, tool_runner, model=model_for("productivity"), agent="productivity")
        except Exception as e:
            logger.error(f"Productivity agent failed for {task_id}: {e}")
            return ProductivityResult(summary=f"Error: {e}")

        # Parse JSON result
        try:
            import re
            cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip())
            cleaned = re.sub(r"\s*```$", "", cleaned)
            data = json.loads(cleaned)
            return ProductivityResult(
                actions_taken=data.get("actions_taken", []),
                summary=data.get("summary", ""),
                data=data.get("data", {}),
            )
        except Exception:
            return ProductivityResult(summary=raw)
