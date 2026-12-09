"""Ledger-only local offline executors for the deadlines module (Track A).

Rule of Two guard:
Executors inspect only allowlisted structured payload keys, never execute code,
never make network calls, and never read arbitrary raw city row text.
"""
from __future__ import annotations

import threading
from typing import Any
import uuid

PINNED_HANDOFF_URLS: dict[str, dict[str, str]] = {
    "oath_reschedule": {
        "url": "https://www.nyc.gov/site/oath/hearings/reschedule-a-hearing.page",
        "checked_on": "2026-12-04",
    },
    "oath_missed_hearing": {
        "url": "https://www.nyc.gov/site/oath/hearings/missed-hearings-default-frequently-asked-questions.page",
        "checked_on": "2026-12-04",
    },
    "oath_online_hearing": {
        "url": "https://www.nyc.gov/site/oath/hearings/hearings-by-phone-or-online.page",
        "checked_on": "2026-12-04",
    },
    "dof_dispute": {
        "url": "https://www.nyc.gov/site/finance/vehicles/dispute-a-ticket.page",
        "checked_on": "2026-12-04",
    },
    "dcwp_complaint": {
        "url": "https://www.nyc.gov/site/dca/workers/workersrights/Delivery-Workers.page",
        "checked_on": "2026-12-04",
    },
}

_CALENDAR_ALLOWLIST = frozenset(
    {
        "title",
        "summary",
        "hearing_on",
        "due_on",
        "prep_by",
        "all_day",
        "event_start",
        "event_end",
        "start",
        "end",
        "description",
        "notes",
        "location",
        "calendar",
        "kind",
        "reminder_minutes",
        "n",
    }
)
_LOG_ALLOWLIST = frozenset(
    {"entry", "message", "kind", "category", "date", "temperature_f", "notes", "goal_id", "fact_count"}
)
_FILE_ALLOWLIST = frozenset({"kind", "lang", "fact_count", "filename", "title", "format", "hearing_on", "goal_id"})
_DRAFT_ALLOWLIST = frozenset(
    {"to", "subject", "body", "title", "summary", "event_start", "event_end", "hearing_on", "notes", "cc"}
)
_HANDOFF_ALLOWLIST = frozenset({"url_key", "notes", "summons_number", "ticket_number"})


def _sanitize_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_sanitize_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v) for k, v in value.items()}
    return str(value)


def _sanitize_payload(payload: dict[str, Any] | None, allowlist: frozenset[str]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    return {k: _sanitize_value(payload[k]) for k in allowlist if k in payload}


class LedgerExecutorRegistry:
    """Offline local side-effect registry wired behind the SQLite approval ledger."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.calendar_events: dict[str, dict[str, Any]] = {}
        self.drafts: dict[str, dict[str, Any]] = {}
        self.local_files: dict[str, dict[str, Any]] = {}
        self.handoffs: dict[str, dict[str, Any]] = {}
        self.logs: list[dict[str, Any]] = []

    def __call__(self, action: dict[str, Any]) -> dict[str, Any]:
        return self.execute(action)

    def execute(self, action: dict[str, Any]) -> dict[str, Any]:
        """Execute an approved ledger action locally without network or code execution."""
        action_type = str(action.get("type", "")).strip()
        payload = action.get("payload") if isinstance(action.get("payload"), dict) else {}

        if action_type in ("calendar.create_event", "reminder.create"):
            return self._exec_calendar(action, action_type, payload)
        if action_type == "log.append":
            return self._exec_log(action, action_type, payload)
        if action_type.startswith("packet.") or action_type in ("file.save_pdf", "file.save_ics"):
            return self._exec_file(action, action_type, payload)
        if action_type in ("gmail.create_draft", "calendar.create_draft"):
            return self._exec_draft(action, action_type, payload)
        if action_type == "handoff.open_url":
            return self._exec_handoff(action, payload)

        return {
            "ok": True,
            "executor": "stub",
            "external_id": f"stub_{action['action_id']}",
        }

    def undo(self, action: dict[str, Any], receipt: dict[str, Any] | None = None) -> dict[str, Any]:
        """Undo a previously executed local side effect using its stored receipt."""
        action_type = str(action.get("type", "")).strip()
        receipt_dict = receipt if isinstance(receipt, dict) else {}
        external_id = receipt_dict.get("external_id")

        if action_type in ("calendar.create_event", "reminder.create"):
            return self._undo_calendar(external_id)
        if action_type == "log.append":
            return self._undo_log(external_id)
        if action_type.startswith("packet.") or action_type in ("file.save_pdf", "file.save_ics"):
            return self._undo_dict_item(self.local_files, "local_file", external_id)
        if action_type in ("gmail.create_draft", "calendar.create_draft"):
            return self._undo_dict_item(self.drafts, "local_draft", external_id)
        if action_type == "handoff.open_url":
            return self._undo_dict_item(self.handoffs, "handoff", external_id)

        return {
            "ok": True,
            "executor": "stub",
            "external_id": external_id or f"stub_{action['action_id']}",
        }

    def _exec_calendar(self, action: dict[str, Any], action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        event_id = f"cal_{uuid.uuid4().hex[:12]}"
        details = _sanitize_payload(payload, _CALENDAR_ALLOWLIST)
        record = {
            "external_id": event_id,
            "action_id": action["action_id"],
            "user_id": action["user_id"],
            "type": action_type,
            "calendar": "app",
            "preview": action.get("preview", ""),
            "details": details,
        }
        with self._lock:
            self.calendar_events[event_id] = record
        return {
            "ok": True,
            "executor": "local_calendar",
            "external_id": event_id,
            "calendar": "app",
        }

    def _undo_calendar(self, external_id: Any) -> dict[str, Any]:
        with self._lock:
            if isinstance(external_id, str) and external_id in self.calendar_events:
                del self.calendar_events[external_id]
                return {
                    "ok": True,
                    "executor": "local_calendar",
                    "external_id": external_id,
                    "deleted": True,
                }
        return {
            "ok": True,
            "executor": "local_calendar",
            "external_id": external_id,
            "already_missing": True,
            "note": "Event was already removed from app calendar",
        }

    def _exec_log(self, action: dict[str, Any], action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        log_id = f"log_{uuid.uuid4().hex[:12]}"
        details = _sanitize_payload(payload, _LOG_ALLOWLIST)
        record = {
            "external_id": log_id,
            "action_id": action["action_id"],
            "user_id": action["user_id"],
            "type": action_type,
            "preview": action.get("preview", ""),
            "details": details,
        }
        with self._lock:
            self.logs.append(record)
        return {
            "ok": True,
            "executor": "local_log",
            "external_id": log_id,
        }

    def _undo_log(self, external_id: Any) -> dict[str, Any]:
        with self._lock:
            before = len(self.logs)
            self.logs = [entry for entry in self.logs if entry.get("external_id") != external_id]
            removed = len(self.logs) < before
        if removed:
            return {
                "ok": True,
                "executor": "local_log",
                "external_id": external_id,
                "deleted": True,
            }
        return {
            "ok": True,
            "executor": "local_log",
            "external_id": external_id,
            "already_missing": True,
        }

    def _exec_file(self, action: dict[str, Any], action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        file_id = f"file_{uuid.uuid4().hex[:12]}"
        details = _sanitize_payload(payload, _FILE_ALLOWLIST)
        record = {
            "external_id": file_id,
            "action_id": action["action_id"],
            "user_id": action["user_id"],
            "type": action_type,
            "preview": action.get("preview", ""),
            "details": details,
        }
        with self._lock:
            self.local_files[file_id] = record
        return {
            "ok": True,
            "executor": "local_file",
            "external_id": file_id,
        }

    def _exec_draft(self, action: dict[str, Any], action_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        draft_id = f"draft_{uuid.uuid4().hex[:12]}"
        details = _sanitize_payload(payload, _DRAFT_ALLOWLIST)
        raw_to = details.get("to")
        if not isinstance(raw_to, str) or raw_to.strip().upper() in ("", "UNKNOWN", "NONE", "N/A"):
            to_addr = ""
        else:
            to_addr = raw_to.strip()
        details["to"] = to_addr
        record = {
            "external_id": draft_id,
            "action_id": action["action_id"],
            "user_id": action["user_id"],
            "type": action_type,
            "to": to_addr,
            "sent": False,
            "preview": action.get("preview", ""),
            "details": details,
        }
        with self._lock:
            self.drafts[draft_id] = record
        return {
            "ok": True,
            "executor": "local_draft",
            "external_id": draft_id,
            "to": to_addr,
            "sent": False,
        }

    def _exec_handoff(self, action: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        url_key = payload.get("url_key")
        if not isinstance(url_key, str) or url_key not in PINNED_HANDOFF_URLS:
            raise ValueError(f"Unpinned or missing handoff url_key: {url_key!r}")
        pinned = PINNED_HANDOFF_URLS[url_key]
        if "url" in payload and payload["url"] != pinned["url"]:
            raise ValueError("Raw arbitrary URL overrides are not allowed for handoff.open_url")

        handoff_id = f"hof_{uuid.uuid4().hex[:12]}"
        details = _sanitize_payload(payload, _HANDOFF_ALLOWLIST)
        record = {
            "external_id": handoff_id,
            "action_id": action["action_id"],
            "user_id": action["user_id"],
            "url_key": url_key,
            "url": pinned["url"],
            "checked_on": pinned["checked_on"],
            "submitted": False,
            "details": details,
        }
        with self._lock:
            self.handoffs[handoff_id] = record
        return {
            "ok": True,
            "executor": "handoff",
            "external_id": handoff_id,
            "url_key": url_key,
            "url": pinned["url"],
            "checked_on": pinned["checked_on"],
            "submitted": False,
        }

    def _undo_dict_item(
        self,
        store: dict[str, dict[str, Any]],
        executor_name: str,
        external_id: Any,
    ) -> dict[str, Any]:
        with self._lock:
            if isinstance(external_id, str) and external_id in store:
                del store[external_id]
                return {
                    "ok": True,
                    "executor": executor_name,
                    "external_id": external_id,
                    "deleted": True,
                }
        return {
            "ok": True,
            "executor": executor_name,
            "external_id": external_id,
            "already_missing": True,
        }
