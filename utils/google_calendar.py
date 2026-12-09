from __future__ import annotations
"""
Google Calendar API wrapper.

Handles token refresh on every call and sandbox mode.
All methods return plain dicts.
"""
import logging
import time
from typing import Optional

from config import SANDBOX_MODE

logger = logging.getLogger(__name__)

_RATE_LIMIT_DELAY = 0.05  # 500 requests per 100 sec limit


def _build_service():
    from googleapiclient.discovery import build
    from utils.google_auth import get_google_credentials
    creds = get_google_credentials()
    return build("calendar", "v3", credentials=creds)


def _rate_limit():
    time.sleep(_RATE_LIMIT_DELAY)


def list_events(time_min: str = None, time_max: str = None,
                max_results: int = 10, calendar_id: str = "primary") -> dict:
    if SANDBOX_MODE:
        return {"events": [
            {"id": "evt1", "summary": "Team standup", "start": "2026-03-26T09:00:00",
             "end": "2026-03-26T09:30:00", "attendees": []},
            {"id": "evt2", "summary": "Dentist appointment", "start": "2026-03-27T14:00:00",
             "end": "2026-03-27T15:00:00", "attendees": []},
        ]}
    try:
        from datetime import datetime, timezone
        svc = _build_service()
        _rate_limit()
        kwargs = {
            "calendarId": calendar_id,
            "maxResults": max_results,
            "singleEvents": True,
            "orderBy": "startTime",
        }
        if time_min:
            kwargs["timeMin"] = time_min
        else:
            kwargs["timeMin"] = datetime.now(timezone.utc).isoformat()
        if time_max:
            kwargs["timeMax"] = time_max

        resp = svc.events().list(**kwargs).execute()
        events = []
        for ev in resp.get("items", []):
            start = ev.get("start", {})
            end = ev.get("end", {})
            events.append({
                "id": ev.get("id"),
                "summary": ev.get("summary", ""),
                "start": start.get("dateTime", start.get("date", "")),
                "end": end.get("dateTime", end.get("date", "")),
                "description": ev.get("description", ""),
                "attendees": [a.get("email") for a in ev.get("attendees", [])],
            })
        return {"events": events}
    except Exception as e:
        logger.warning(f"Calendar list_events failed: {e}")
        return {"error": str(e)}


def get_event(event_id: str, calendar_id: str = "primary") -> dict:
    if SANDBOX_MODE:
        return {"id": event_id, "summary": "Sandbox event",
                "start": "2026-03-26T09:00:00", "end": "2026-03-26T10:00:00"}
    try:
        svc = _build_service()
        _rate_limit()
        ev = svc.events().get(calendarId=calendar_id, eventId=event_id).execute()
        start = ev.get("start", {})
        end = ev.get("end", {})
        return {
            "id": ev.get("id"),
            "summary": ev.get("summary", ""),
            "start": start.get("dateTime", start.get("date", "")),
            "end": end.get("dateTime", end.get("date", "")),
            "description": ev.get("description", ""),
            "attendees": [a.get("email") for a in ev.get("attendees", [])],
        }
    except Exception as e:
        logger.warning(f"Calendar get_event failed: {e}")
        return {"error": str(e)}


def create_event(summary: str, start: str, end: str, description: str = "",
                 attendees: list = None, calendar_id: str = "primary") -> dict:
    if SANDBOX_MODE:
        return {"status": "created_sandbox", "event": {
            "summary": summary, "start": start, "end": end
        }}
    try:
        svc = _build_service()
        body = {
            "summary": summary,
            "start": {"dateTime": start, "timeZone": "UTC"},
            "end": {"dateTime": end, "timeZone": "UTC"},
            "description": description,
        }
        if attendees:
            body["attendees"] = [{"email": a} for a in attendees]
        _rate_limit()
        ev = svc.events().insert(calendarId=calendar_id, body=body).execute()
        return {"status": "created", "id": ev.get("id"), "summary": summary,
                "start": start, "end": end}
    except Exception as e:
        logger.warning(f"Calendar create_event failed: {e}")
        return {"error": str(e)}


def update_event(event_id: str, summary: str = None, start: str = None,
                 end: str = None, description: str = None,
                 attendees: list = None, calendar_id: str = "primary") -> dict:
    if SANDBOX_MODE:
        return {"status": "updated_sandbox", "event_id": event_id}
    try:
        svc = _build_service()
        _rate_limit()
        ev = svc.events().get(calendarId=calendar_id, eventId=event_id).execute()
        if summary is not None:
            ev["summary"] = summary
        if start is not None:
            ev["start"] = {"dateTime": start, "timeZone": "UTC"}
        if end is not None:
            ev["end"] = {"dateTime": end, "timeZone": "UTC"}
        if description is not None:
            ev["description"] = description
        if attendees is not None:
            ev["attendees"] = [{"email": a} for a in attendees]
        _rate_limit()
        updated = svc.events().update(
            calendarId=calendar_id, eventId=event_id, body=ev
        ).execute()
        return {"status": "updated", "id": updated.get("id")}
    except Exception as e:
        logger.warning(f"Calendar update_event failed: {e}")
        return {"error": str(e)}


def delete_event(event_id: str, calendar_id: str = "primary") -> dict:
    if SANDBOX_MODE:
        return {"status": "deleted_sandbox", "event_id": event_id}
    try:
        svc = _build_service()
        _rate_limit()
        svc.events().delete(calendarId=calendar_id, eventId=event_id).execute()
        return {"status": "deleted", "event_id": event_id}
    except Exception as e:
        logger.warning(f"Calendar delete_event failed: {e}")
        return {"error": str(e)}
