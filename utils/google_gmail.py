from __future__ import annotations
"""
Gmail API wrapper.

Handles token refresh on every call, rate limiting, and sandbox mode.
All methods return plain dicts — never raise on API errors (return error dict instead).
"""
import base64
import logging
import time
from email.mime.text import MIMEText
from typing import Optional

from config import SANDBOX_MODE

logger = logging.getLogger(__name__)

_RATE_LIMIT_DELAY = 0.1  # seconds between calls (~250 quota units/sec)


def _build_service():
    from googleapiclient.discovery import build
    from utils.google_auth import get_google_credentials
    creds = get_google_credentials()
    return build("gmail", "v1", credentials=creds)


def _rate_limit():
    time.sleep(_RATE_LIMIT_DELAY)


def list_emails(query: str = "", max_results: int = 10) -> dict:
    if SANDBOX_MODE:
        return {"emails": [
            {"id": "msg1", "subject": "Meeting tomorrow", "from": "alice@example.com",
             "snippet": "Can we move the meeting to 3pm?", "date": "2026-03-25"},
            {"id": "msg2", "subject": "Invoice #1234", "from": "billing@vendor.com",
             "snippet": "Your invoice is ready.", "date": "2026-03-24"},
        ]}
    try:
        svc = _build_service()
        _rate_limit()
        resp = svc.users().messages().list(
            userId="me", q=query, maxResults=max_results
        ).execute()
        messages = resp.get("messages", [])
        emails = []
        for m in messages[:max_results]:
            meta = svc.users().messages().get(
                userId="me", id=m["id"],
                format="metadata",
                metadataHeaders=["Subject", "From", "Date"],
            ).execute()
            headers = {h["name"]: h["value"] for h in meta.get("payload", {}).get("headers", [])}
            emails.append({
                "id": m["id"],
                "subject": headers.get("Subject", ""),
                "from": headers.get("From", ""),
                "date": headers.get("Date", ""),
                "snippet": meta.get("snippet", ""),
            })
            _rate_limit()
        return {"emails": emails}
    except Exception as e:
        logger.warning(f"Gmail list_emails failed: {e}")
        return {"error": str(e)}


def read_email(message_id: str) -> dict:
    if SANDBOX_MODE:
        return {"id": message_id, "subject": "Meeting tomorrow",
                "from": "alice@example.com", "body": "Can we move the meeting to 3pm?",
                "date": "2026-03-25"}
    try:
        svc = _build_service()
        _rate_limit()
        msg = svc.users().messages().get(
            userId="me", id=message_id, format="full"
        ).execute()
        headers = {h["name"]: h["value"]
                   for h in msg.get("payload", {}).get("headers", [])}
        body = _extract_body(msg.get("payload", {}))
        return {
            "id": message_id,
            "subject": headers.get("Subject", ""),
            "from": headers.get("From", ""),
            "date": headers.get("Date", ""),
            "body": body[:4000],
        }
    except Exception as e:
        logger.warning(f"Gmail read_email failed: {e}")
        return {"error": str(e)}


def send_email(to: str, subject: str, body: str) -> dict:
    if SANDBOX_MODE:
        return {"status": "sent_sandbox", "to": to, "subject": subject}
    try:
        svc = _build_service()
        message = MIMEText(body)
        message["to"] = to
        message["subject"] = subject
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        _rate_limit()
        sent = svc.users().messages().send(
            userId="me", body={"raw": raw}
        ).execute()
        return {"status": "sent", "id": sent.get("id"), "to": to, "subject": subject}
    except Exception as e:
        logger.warning(f"Gmail send_email failed: {e}")
        return {"error": str(e)}


def draft_email(to: str, subject: str, body: str) -> dict:
    if SANDBOX_MODE:
        return {"status": "draft_created_sandbox", "to": to, "subject": subject}
    try:
        svc = _build_service()
        message = MIMEText(body)
        message["to"] = to
        message["subject"] = subject
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        _rate_limit()
        draft = svc.users().drafts().create(
            userId="me", body={"message": {"raw": raw}}
        ).execute()
        return {"status": "draft_created", "id": draft.get("id"), "to": to, "subject": subject}
    except Exception as e:
        logger.warning(f"Gmail draft_email failed: {e}")
        return {"error": str(e)}


def reply_email(thread_id: str, to: str, body: str, subject: str = "") -> dict:
    if SANDBOX_MODE:
        return {"status": "reply_sent_sandbox", "thread_id": thread_id, "to": to}
    try:
        svc = _build_service()
        message = MIMEText(body)
        message["to"] = to
        if subject:
            message["subject"] = subject
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        _rate_limit()
        sent = svc.users().messages().send(
            userId="me",
            body={"raw": raw, "threadId": thread_id},
        ).execute()
        return {"status": "reply_sent", "id": sent.get("id"), "thread_id": thread_id}
    except Exception as e:
        logger.warning(f"Gmail reply_email failed: {e}")
        return {"error": str(e)}


def _extract_body(payload: dict) -> str:
    """Recursively extract plain-text body from a Gmail message payload."""
    if payload.get("mimeType") == "text/plain":
        data = payload.get("body", {}).get("data", "")
        if data:
            return base64.urlsafe_b64decode(data + "==").decode(errors="replace")
    for part in payload.get("parts", []):
        result = _extract_body(part)
        if result:
            return result
    return ""
