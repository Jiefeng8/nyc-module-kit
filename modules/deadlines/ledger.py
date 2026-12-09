"""SQLite-backed approval ledger for the deadlines module (Track A).

Every team proposes actions here. Nothing runs without either:
1. The user approving the exact preview hash before the 15-minute TTL expires, OR
2. A live standing permission (Grant) created by the user in the web app.

Enforces the four autonomy levels (plan/SHARED.md §5.3):
- Level 0 (tiers R, L): never auto-executed via grants; tier L stays proposed here.
- Level 1 (tier A, tier S inside an existing group): auto-executes under a live grant
  within scope, numeric limits, 3/day per-grant cap, and 10/day per-user cap.
- Level 2 (tiers D, H, tier S to new people, or proposed_by="outside_ai"): always asks.
- Level 3 (submit.*, pay.*, government.submit*, payment.*, tier="NEVER"): immediately refused.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Any, Callable, Iterable
import uuid
import weakref

try:
    from .ledger_executors import LedgerExecutorRegistry
except ImportError:
    from ledger_executors import LedgerExecutorRegistry

DEFAULT_TTL_SECONDS = 900  # 15 minutes
DEFAULT_UNDO_HOURS = 24
DEFAULT_GRANT_DAYS = 30
DEFAULT_MAX_PER_GRANT_PER_DAY = 3
MAX_AUTO_ACTIONS_PER_USER_PER_DAY = 10
AUTO_PAUSE_UNDO_THRESHOLD = 2
AUTO_PAUSE_WINDOW_DAYS = 7

FORBIDDEN_ACTION_EXACT = frozenset({"submit_or_pay", "submit_form", "pay_ticket"})
FORBIDDEN_ACTION_PREFIXES = ("submit.", "pay.", "government.submit", "payment.", "submit_", "pay_")
_DROP_NAME_FIELDS = frozenset({"respondent_last_name", "respondent_name", "applicant_name", "legalname"})
_MATERIAL_FACTS_SEP = " | Material facts: "


def _mask_summons_value(raw: Any) -> str:
    if raw is None:
        return "UNKNOWN"
    s = str(raw).strip()
    if not s:
        return "UNKNOWN"
    if len(s) <= 4:
        return "*" * len(s)
    return ("*" * (len(s) - 4)) + s[-4:]


def _sanitize_fact_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in _DROP_NAME_FIELDS:
                continue
            if kl in ("summons_number", "ticket_number"):
                out[k] = _mask_summons_value(v)
            else:
                out[k] = _sanitize_fact_obj(v)
        return out
    if isinstance(obj, list):
        return [_sanitize_fact_obj(item) for item in obj]
    return obj


def _extract_sanitized_card_facts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw_facts = payload.get("facts")
    if not isinstance(raw_facts, list):
        return []
    return [_sanitize_fact_obj(item) for item in raw_facts if isinstance(item, dict)]


def _summarize_packet_facts(payload: dict[str, Any], *, max_facts: int = 5) -> str:
    facts = _extract_sanitized_card_facts(payload)
    if not facts:
        return ""
    parts: list[str] = []
    for idx, fact in enumerate(facts[:max_facts], start=1):
        source = str(fact.get("source") or "UNKNOWN")
        details: list[str] = []
        val = fact.get("value")
        if isinstance(val, dict):
            for k in sorted(val.keys()):
                v = val[k]
                if v is None or v == "":
                    continue
                if isinstance(v, (dict, list)):
                    continue
                details.append(f"{k}={v}")
        elif val is not None and val != "":
            details.append(f"value={val}")
        fetched_at = fact.get("fetched_at")
        if isinstance(fetched_at, str) and fetched_at.strip():
            details.append(f"as_of={fetched_at.strip()}")
        detail_str = f" ({', '.join(details)})" if details else ""
        parts.append(f"[{idx}] {source}{detail_str}")
    if len(facts) > max_facts:
        parts.append(f"(+{len(facts) - max_facts} more)")
    pdf_sha = payload.get("pdf_sha256")
    if isinstance(pdf_sha, str) and pdf_sha.strip():
        parts.append(f"pdf_sha256={pdf_sha.strip()[:12]}")
    return "; ".join(parts)


def _enrich_packet_preview(action_type: str, payload: dict[str, Any], preview: str) -> str:
    """Include sanitized material facts in packet.* approval previews before hashing."""
    if not action_type.startswith("packet."):
        return preview
    base = preview.split(_MATERIAL_FACTS_SEP, 1)[0]
    summary = _summarize_packet_facts(payload)
    if not summary:
        return base
    return f"{base}{_MATERIAL_FACTS_SEP}{summary}"

ExecutorFn = Callable[[dict[str, Any]], dict[str, Any]]
UndoExecutorFn = Callable[[dict[str, Any], dict[str, Any] | None], dict[str, Any]]
EventCallback = Callable[[dict[str, Any]], Any]
ResumeHandler = Callable[[str, dict[str, Any]], Any]


def build_interrupt_resume_payload(action: dict[str, Any]) -> dict[str, Any]:
    """Return the stored receipt payload for an interrupted Deep Agents thread without executing anything."""
    return {
        "thread_id": action.get("thread_id"),
        "action_id": action["action_id"],
        "status": action["status"],
        "receipt": action.get("receipt"),
    }


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _utc_day(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).date().isoformat()


def _is_forbidden_action(action_type: str, tier: str) -> bool:
    if str(tier).strip().upper() == "NEVER":
        return True
    normalized = str(action_type).strip().lower()
    return (
        normalized in FORBIDDEN_ACTION_EXACT
        or normalized.startswith(FORBIDDEN_ACTION_PREFIXES)
        or normalized.endswith((".submit", ".pay"))
    )


def _validate_grant_inputs(scope: Any, limits: Any, expires_at: Any, now: datetime) -> tuple[dict[str, Any], dict[str, Any], str]:
    if not isinstance(scope, dict):
        raise ValueError("Grant scope must be an object")
    if limits is not None and not isinstance(limits, dict):
        raise ValueError("Grant limits must be an object")
    normalized_limits = {"max_per_day": DEFAULT_MAX_PER_GRANT_PER_DAY, **(limits or {})}
    max_per_day = normalized_limits.get("max_per_day")
    if not isinstance(max_per_day, int) or isinstance(max_per_day, bool) or max_per_day <= 0:
        raise ValueError("Grant max_per_day must be a positive integer")
    if expires_at is None:
        resolved_expires_at = _iso(now + timedelta(days=DEFAULT_GRANT_DAYS))
    else:
        if not isinstance(expires_at, str):
            raise ValueError("Grant expires_at must be an ISO timestamp")
        try:
            parsed_expiry = _parse_iso(expires_at)
        except (TypeError, ValueError) as exc:
            raise ValueError("Grant expires_at must be a valid ISO timestamp") from exc
        resolved_expires_at = _iso(parsed_expiry)
    return scope, normalized_limits, resolved_expires_at


def compute_plan_hash(user_id: str, action_type: str, tier: str, payload: dict[str, Any], preview: str) -> str:
    """Deterministic fingerprint binding an approval to the exact preview shown."""
    canonical = json.dumps(
        {"user_id": user_id, "type": action_type, "tier": tier, "payload": payload, "preview": preview},
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_undo_until(ts: datetime, payload: dict[str, Any]) -> str:
    """Compute undo deadline: min(now + 24h, payload['event_start']) if valid ISO."""
    default_undo = ts + timedelta(hours=DEFAULT_UNDO_HOURS)
    event_start = payload.get("event_start")
    if isinstance(event_start, str) and event_start.strip():
        try:
            event_dt = _parse_iso(event_start)
            return _iso(min(default_undo, event_dt))
        except ValueError:
            pass
    return _iso(default_undo)


def _limits_fit(limits: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Verify payload numeric values satisfy grant limits (e.g. max_shift_minutes -> shift_minutes)."""
    for limit_key, limit_val in limits.items():
        if limit_key == "max_per_day":
            continue
        if not isinstance(limit_val, (int, float)) or isinstance(limit_val, bool):
            continue
        if limit_key.startswith("max_"):
            metric_key = limit_key[4:]
            metric_val = payload.get(metric_key)
            if metric_val is not None:
                if not isinstance(metric_val, (int, float)) or isinstance(metric_val, bool):
                    return False
                if metric_val > limit_val:
                    return False
        elif limit_key.startswith("min_"):
            metric_key = limit_key[4:]
            metric_val = payload.get(metric_key)
            if metric_val is not None:
                if not isinstance(metric_val, (int, float)) or isinstance(metric_val, bool):
                    return False
                if metric_val < limit_val:
                    return False
    return True


def _scope_matches(grant_scope: dict[str, Any], candidate_scope: dict[str, Any]) -> bool:
    """Return True if every key/value in grant_scope matches candidate_scope."""
    return all(candidate_scope.get(k) == v for k, v in grant_scope.items())


class SQLiteLedger:
    """SQLite-persisted approval ledger, standing-permission engine, and event outbox."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        executor: ExecutorFn | None = None,
        undo_executor: UndoExecutorFn | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self._default_registry: LedgerExecutorRegistry | None = None
        self._executor: ExecutorFn | None = None
        self._undo_executor: UndoExecutorFn | None = None
        self._lock = threading.RLock()
        self._listeners: dict[str, list[EventCallback]] = {}
        self._resume_handlers: list[ResumeHandler] = []
        self.set_executor(executor, undo_executor=undo_executor)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        self._finalizer = weakref.finalize(self, self._conn.close)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS actions (
                    action_id TEXT PRIMARY KEY,
                    plan_hash TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    goal_id TEXT,
                    plan_id TEXT,
                    tier TEXT NOT NULL,
                    type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    scope_json TEXT,
                    preview TEXT NOT NULL,
                    status TEXT NOT NULL,
                    approved_at TEXT,
                    ttl TEXT NOT NULL,
                    receipt_json TEXT,
                    undo_of TEXT,
                    thread_id TEXT,
                    decided_by TEXT,
                    grant_id TEXT,
                    undo_until TEXT,
                    proposed_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_actions_user_status
                    ON actions (user_id, status);

                CREATE TABLE IF NOT EXISTS receipts_by_hash (
                    plan_hash TEXT PRIMARY KEY,
                    receipt_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS grants (
                    grant_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    scope_json TEXT NOT NULL,
                    limits_json TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    created_via TEXT NOT NULL,
                    revoked_at TEXT,
                    paused_at TEXT,
                    expired_at TEXT,
                    uses INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_grants_user_type
                    ON grants (user_id, action_type);

                CREATE TABLE IF NOT EXISTS grant_uses (
                    use_id TEXT PRIMARY KEY,
                    grant_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    action_id TEXT NOT NULL,
                    used_day TEXT NOT NULL,
                    used_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_grant_uses_grant_day
                    ON grant_uses (grant_id, used_day);
                CREATE INDEX IF NOT EXISTS idx_grant_uses_user_day
                    ON grant_uses (user_id, used_day);

                CREATE TABLE IF NOT EXISTS undo_events (
                    undo_id TEXT PRIMARY KEY,
                    action_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    grant_id TEXT,
                    undone_at TEXT NOT NULL,
                    receipt_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_undo_events_grant
                    ON undo_events (grant_id);

                CREATE TABLE IF NOT EXISTS paused_users (
                    user_id TEXT PRIMARY KEY,
                    paused_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS global_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    topic TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_topic
                    ON events (topic);

                CREATE TABLE IF NOT EXISTS card_nonces (
                    nonce TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    action_id TEXT NOT NULL,
                    plan_hash TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    used_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_card_nonces_action
                    ON card_nonces (action_id);

                CREATE TABLE IF NOT EXISTS thread_resumes (
                    resume_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    action_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    receipt_json TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_thread_resumes_thread
                    ON thread_resumes (thread_id);

                CREATE TABLE IF NOT EXISTS execution_locks (
                    plan_hash TEXT PRIMARY KEY,
                    action_id TEXT NOT NULL,
                    claimed_at TEXT NOT NULL
                );
                """
            )

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            if not self._closed:
                self._finalizer()
                self._closed = True

    def __enter__(self) -> SQLiteLedger:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    @property
    def executor_registry(self) -> LedgerExecutorRegistry | None:
        """Return the active LedgerExecutorRegistry if one is attached."""
        if self._default_registry is not None:
            return self._default_registry
        if isinstance(self._executor, LedgerExecutorRegistry):
            return self._executor
        return None

    def set_executor(
        self,
        executor: ExecutorFn | None,
        undo_executor: UndoExecutorFn | None = None,
    ) -> None:
        """Attach or replace the ledger action executor and optional undo hook."""
        with self._lock:
            if executor is None:
                if self._default_registry is None:
                    self._default_registry = LedgerExecutorRegistry()
                self._executor = self._default_registry
                self._undo_executor = undo_executor if undo_executor is not None else self._default_registry.undo
            else:
                self._default_registry = None
                self._executor = executor
                if undo_executor is not None:
                    self._undo_executor = undo_executor
                else:
                    maybe_undo = getattr(executor, "undo", None)
                    self._undo_executor = maybe_undo if callable(maybe_undo) else None

    # ---- Backward-compatible property views ----

    @property
    def actions(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM actions").fetchall()
            return {r["action_id"]: self._row_to_action(r) for r in rows}

    @property
    def receipts_by_hash(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT plan_hash, receipt_json FROM receipts_by_hash").fetchall()
            return {r["plan_hash"]: json.loads(r["receipt_json"]) for r in rows}

    @property
    def grants(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM grants").fetchall()
            return {r["grant_id"]: self._row_to_grant(r) for r in rows}

    @property
    def paused_users(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute("SELECT user_id FROM paused_users").fetchall()
            return {r["user_id"] for r in rows}

    @property
    def global_kill_switch(self) -> bool:
        return self.is_global_kill_switch_enabled()

    @global_kill_switch.setter
    def global_kill_switch(self, enabled: bool) -> None:
        self.set_global_kill_switch(bool(enabled))

    # ---- Row serializers ----

    @staticmethod
    def _row_to_action(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "action_id": row["action_id"],
            "plan_hash": row["plan_hash"],
            "user_id": row["user_id"],
            "goal_id": row["goal_id"],
            "plan_id": row["plan_id"],
            "tier": row["tier"],
            "type": row["type"],
            "payload": json.loads(row["payload_json"]),
            "preview": row["preview"],
            "status": row["status"],
            "approved_at": row["approved_at"],
            "ttl": row["ttl"],
            "receipt": json.loads(row["receipt_json"]) if row["receipt_json"] is not None else None,
            "undo_of": row["undo_of"],
            "thread_id": row["thread_id"],
            "decided_by": row["decided_by"],
            "grant_id": row["grant_id"],
            "undo_until": row["undo_until"],
            "proposed_by": row["proposed_by"],
        }

    @staticmethod
    def _row_to_grant(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "grant_id": row["grant_id"],
            "user_id": row["user_id"],
            "action_type": row["action_type"],
            "tier": row["tier"],
            "scope": json.loads(row["scope_json"]),
            "limits": json.loads(row["limits_json"]),
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
            "created_via": row["created_via"],
            "revoked_at": row["revoked_at"],
            "paused_at": row["paused_at"],
            "uses": row["uses"],
        }

    def _get_action_row(self, action_id: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM actions WHERE action_id = ?", (action_id,)).fetchone()

    def _get_grant_row(self, grant_id: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM grants WHERE grant_id = ?", (grant_id,)).fetchone()

    def get_action(self, action_id: str) -> dict[str, Any] | None:
        """Fetch a single action by id, or None if not found."""
        with self._lock:
            row = self._get_action_row(action_id)
            return self._row_to_action(row) if row is not None else None

    def get_grant(self, grant_id: str) -> dict[str, Any] | None:
        """Fetch a single grant by id, or None if not found."""
        with self._lock:
            row = self._get_grant_row(grant_id)
            return self._row_to_grant(row) if row is not None else None

    # ---- Outbox & subscriptions ----

    def subscribe(self, topic: str, callback: EventCallback) -> None:
        """Register an in-process listener for an event topic."""
        with self._lock:
            self._listeners.setdefault(topic, []).append(callback)

    def list_events(self, topic: str | None = None) -> list[dict[str, Any]]:
        """Return persisted outbox events in emission order, optionally filtered by topic."""
        with self._lock:
            if topic is None:
                rows = self._conn.execute("SELECT * FROM events ORDER BY seq ASC").fetchall()
            elif topic.endswith(".*"):
                prefix = topic[:-1]
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE topic LIKE ? ORDER BY seq ASC",
                    (prefix + "%",),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM events WHERE topic = ? ORDER BY seq ASC",
                    (topic,),
                ).fetchall()
            return [
                {
                    "event_id": r["event_id"],
                    "topic": r["topic"],
                    "payload": json.loads(r["payload_json"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def emit_event(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        now: datetime | None = None,
        event_id: str | None = None,
        notify: bool = True,
    ) -> dict[str, Any]:
        """Persist an event once. Transactional callers can notify after acknowledging it."""
        event_id = event_id or f"evt_{uuid.uuid4().hex[:12]}"
        payload_json = json.dumps(payload, sort_keys=True)
        created_at = _iso(_utc_now(now))
        with self._lock, self._conn:
            inserted = self._conn.execute(
                """INSERT INTO events (event_id, topic, payload_json, created_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(event_id) DO NOTHING""",
                (event_id, topic, payload_json, created_at),
            ).rowcount
            if not inserted:
                row = self._conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
                topic, payload_json, created_at = row["topic"], row["payload_json"], row["created_at"]
        event = {
            "event_id": event_id,
            "topic": topic,
            "payload": json.loads(payload_json),
            "created_at": created_at,
        }
        if inserted and notify:
            self.notify_event(event)
        return event

    def notify_event(self, event: dict[str, Any]) -> None:
        """Deliver an already persisted event to the current in-process listeners."""
        with self._lock:
            callbacks = list(self._listeners.get(event["topic"], ())) + list(self._listeners.get("*", ()))
        payload_json = json.dumps(event["payload"])
        for callback in callbacks:
            try:
                callback(json.loads(payload_json))
            except Exception:
                # Outbox persistence is authoritative; one consumer must not prevent
                # other in-process listeners from seeing the event.
                continue

    def _emit(self, topic: str, payload: dict[str, Any], *, ts: datetime) -> dict[str, Any]:
        return self.emit_event(topic, payload, now=ts)

    def _emit_card_ready(
        self,
        *,
        kind: str,
        action: dict[str, Any],
        why_mine: str,
        expires_at: str | None,
        ts: datetime,
    ) -> None:
        card: dict[str, Any] = {
            "card_id": f"crd_{uuid.uuid4().hex[:12]}",
            "user_id": action["user_id"],
            "kind": kind,
            "title": action["preview"],
            "why_mine": why_mine,
            "facts": _extract_sanitized_card_facts(action.get("payload") or {}),
            "action_ids": [action["action_id"]],
            "priority": 1,
            "created_at": _iso(ts),
            "dedupe_key": f"{kind}:{action['action_id']}",
            "expires_at": expires_at,
        }
        if action.get("grant_id"):
            card["grant_id"] = action["grant_id"]
        self._emit("card.ready", card, ts=ts)

    # ---- Global kill switch & user pause ----

    def set_global_kill_switch(self, enabled: bool) -> bool:
        """Persist the global autonomy kill switch."""
        val = bool(enabled)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO global_settings (key, value_json) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
                """,
                ("global_kill_switch", json.dumps(val)),
            )
        return val

    def is_global_kill_switch_enabled(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM global_settings WHERE key = ?",
                ("global_kill_switch",),
            ).fetchone()
            return bool(json.loads(row["value_json"])) if row is not None else False

    def is_user_paused(self, user_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM paused_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            return row is not None

    def pause_autonomy(self, user_id: str, paused: bool, *, via: str = "web_app", now: datetime | None = None) -> dict[str, Any]:
        """Pause or resume automatic execution for a user. Resuming requires web_app."""
        if not paused and via != "web_app":
            raise PermissionError("Resuming autonomy is only allowed from the web_app")
        ts = _utc_now(now)
        with self._lock, self._conn:
            if paused:
                self._conn.execute(
                    """
                    INSERT INTO paused_users (user_id, paused_at) VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET paused_at = excluded.paused_at
                    """,
                    (user_id, _iso(ts)),
                )
            else:
                self._conn.execute("DELETE FROM paused_users WHERE user_id = ?", (user_id,))
        return {"user_id": user_id, "paused": bool(paused)}

    # ---- Execution helper ----

    def _run_executor(self, action: dict[str, Any], ts: datetime) -> dict[str, Any]:
        if self._executor is None:
            return {
                "action_id": action["action_id"],
                "plan_hash": action["plan_hash"],
                "executed_at": _iso(ts),
                "executor": "stub",
                "ok": True,
            }
        try:
            raw = self._executor(dict(action))
            receipt = dict(raw) if isinstance(raw, dict) else {"result": raw}
            receipt.setdefault("action_id", action["action_id"])
            receipt.setdefault("plan_hash", action["plan_hash"])
            receipt.setdefault("executed_at", _iso(ts))
            receipt.setdefault("ok", True)
            return receipt
        except Exception as exc:
            return {
                "action_id": action["action_id"],
                "plan_hash": action["plan_hash"],
                "executed_at": _iso(ts),
                "executor": "error",
                "ok": False,
                "error": str(exc),
            }

    def _persist_execution(
        self,
        action: dict[str, Any],
        ts: datetime,
        *,
        release_lock: bool = False,
    ) -> dict[str, Any]:
        """Execute an approved action, store receipt, update SQLite, release execution lock, and emit events."""
        try:
            receipt = self._run_executor(action, ts)
            ok = bool(receipt.get("ok", True))
            if ok:
                status = "executed"
                undo_until = _compute_undo_until(ts, action["payload"])
            else:
                status = "failed"
                undo_until = None

            with self._lock, self._conn:
                if ok:
                    self._conn.execute(
                        """
                        INSERT INTO receipts_by_hash (plan_hash, receipt_json, created_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(plan_hash) DO UPDATE SET receipt_json = excluded.receipt_json
                        """,
                        (action["plan_hash"], json.dumps(receipt, sort_keys=True), _iso(ts)),
                    )
                self._conn.execute(
                    """
                    UPDATE actions
                    SET status = ?, approved_at = ?, decided_by = ?, grant_id = ?,
                        receipt_json = ?, undo_until = ?
                    WHERE action_id = ?
                    """,
                    (
                        status,
                        action["approved_at"],
                        action["decided_by"],
                        action["grant_id"],
                        json.dumps(receipt, sort_keys=True),
                        undo_until,
                        action["action_id"],
                    ),
                )
                if release_lock:
                    self._conn.execute(
                        "DELETE FROM execution_locks WHERE plan_hash = ? AND action_id = ?",
                        (action["plan_hash"], action["action_id"]),
                    )
                updated = self._row_to_action(self._get_action_row(action["action_id"]))  # type: ignore[arg-type]
        except BaseException:
            if release_lock:
                with self._lock, self._conn:
                    self._conn.execute(
                        "DELETE FROM execution_locks WHERE plan_hash = ? AND action_id = ?",
                        (action["plan_hash"], action["action_id"]),
                    )
            raise

        self._emit(f"action.{status}", dict(updated), ts=ts)
        return updated

    # ---- Grant matching ----

    def _is_level1_eligible(self, tier: str, payload: dict[str, Any]) -> bool:
        if tier == "A":
            return True
        if tier == "S":
            return payload.get("existing_group") is not False
        return False

    def _find_matching_grant(
        self,
        *,
        user_id: str,
        action_type: str,
        tier: str,
        payload: dict[str, Any],
        scope: dict[str, Any] | None,
        ts: datetime,
    ) -> dict[str, Any] | None:
        if not self._is_level1_eligible(tier, payload):
            return None
        if self.is_global_kill_switch_enabled() or self.is_user_paused(user_id):
            return None

        utc_day = _utc_day(ts)
        candidate_scope = (
            scope
            if scope is not None
            else (payload.get("scope") if isinstance(payload.get("scope"), dict) else payload)
        )

        with self._lock:
            user_day_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM grant_uses WHERE user_id = ? AND used_day = ?",
                (user_id, utc_day),
            ).fetchone()
            if user_day_row["cnt"] >= MAX_AUTO_ACTIONS_PER_USER_PER_DAY:
                return None

            grant_rows = self._conn.execute(
                """
                SELECT * FROM grants
                WHERE user_id = ? AND action_type = ? AND tier = ?
                  AND revoked_at IS NULL AND paused_at IS NULL
                ORDER BY created_at ASC, grant_id ASC
                """,
                (user_id, action_type, tier),
            ).fetchall()

            for row in grant_rows:
                grant = self._row_to_grant(row)
                if _parse_iso(grant["expires_at"]) <= ts:
                    continue
                if tier == "S" and payload.get("existing_group") is not True and not grant["scope"]:
                    continue
                if not _scope_matches(grant["scope"], candidate_scope):
                    continue
                if not _limits_fit(grant["limits"], payload):
                    continue

                max_per_day = int(grant["limits"].get("max_per_day", DEFAULT_MAX_PER_GRANT_PER_DAY))
                grant_day_row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM grant_uses WHERE grant_id = ? AND used_day = ?",
                    (grant["grant_id"], utc_day),
                ).fetchone()
                if grant_day_row["cnt"] >= max_per_day:
                    continue

                return grant

        return None

    # ---- Core ledger API ----

    def propose_action(
        self,
        user_id: str,
        *,
        type: str,
        tier: str,
        payload: dict[str, Any],
        preview: str,
        goal_id: str | None = None,
        plan_id: str | None = None,
        undo_of: str | None = None,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        proposed_by: str = "module",
        scope: dict[str, Any] | None = None,
        thread_id: str | None = None,
        now: datetime | None = None,
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        """Record a proposed action; refuse Level-3, auto-execute Level-1 if covered by a live grant."""
        if _is_forbidden_action(type, tier):
            raise PermissionError("We never submit forms or pay anything")

        ts = _utc_now(now)
        if dedupe_key is not None and (not isinstance(dedupe_key, str) or not dedupe_key.strip()):
            raise ValueError("dedupe_key must be a non-empty string")
        if dedupe_key is None:
            action_id = f"act_{uuid.uuid4().hex[:12]}"
        else:
            identity = json.dumps([user_id, type, dedupe_key])
            action_id = f"act_{hashlib.sha256(identity.encode()).hexdigest()}"
        payload_copy = json.loads(json.dumps(payload))
        scope_copy = json.loads(json.dumps(scope)) if scope is not None else None
        effective_preview = _enrich_packet_preview(type, payload_copy, preview)
        plan_hash = compute_plan_hash(user_id, type, tier, payload_copy, effective_preview)
        ttl = _iso(ts + timedelta(seconds=ttl_seconds))

        claimed_auto_lock = False
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if dedupe_key is not None:
                existing = self._conn.execute(
                    "SELECT * FROM actions WHERE action_id = ? OR substr(action_id, 1, length(?)) = ? ORDER BY created_at DESC, action_id DESC LIMIT 1",
                    (action_id, action_id + "_", action_id + "_"),
                ).fetchone()
                if existing is not None:
                    existing_action = self._row_to_action(existing)
                    if existing_action["status"] not in {"expired", "failed"}:
                        return existing_action
                    # Keep the old row for audit and create a fresh attempt. The
                    # transaction lock makes retry numbering safe across instances.
                    retries = self._conn.execute(
                        "SELECT COUNT(*) AS cnt FROM actions WHERE substr(action_id, 1, length(?)) = ?",
                        (action_id + "_", action_id + "_"),
                    ).fetchone()["cnt"]
                    action_id = f"{action_id}_{retries + 1}"

            matching_grant = None
            if proposed_by == "module":
                matching_grant = self._find_matching_grant(
                    user_id=user_id,
                    action_type=type,
                    tier=tier,
                    payload=payload_copy,
                    scope=scope_copy,
                    ts=ts,
                )
            if matching_grant is not None:
                try:
                    self._conn.execute(
                        "INSERT INTO execution_locks (plan_hash, action_id, claimed_at) VALUES (?, ?, ?)",
                        (plan_hash, action_id, _iso(ts)),
                    )
                    claimed_auto_lock = True
                except sqlite3.IntegrityError:
                    matching_grant = None

            if matching_grant is not None:
                grant_id = matching_grant["grant_id"]
                approved_at = _iso(ts)
                decided_by = f"grant:{grant_id}"
                initial_status = "approved"
            else:
                grant_id = None
                approved_at = None
                decided_by = None
                initial_status = "proposed"

            self._conn.execute(
                """
                INSERT INTO actions (
                    action_id, plan_hash, user_id, goal_id, plan_id, tier, type,
                    payload_json, scope_json, preview, status, approved_at, ttl,
                    receipt_json, undo_of, thread_id, decided_by, grant_id,
                    undo_until, proposed_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    action_id,
                    plan_hash,
                    user_id,
                    goal_id,
                    plan_id,
                    tier,
                    type,
                    json.dumps(payload_copy, sort_keys=True),
                    json.dumps(scope_copy, sort_keys=True) if scope_copy is not None else None,
                    effective_preview,
                    initial_status,
                    approved_at,
                    ttl,
                    None,
                    undo_of,
                    thread_id,
                    decided_by,
                    grant_id,
                    None,
                    proposed_by,
                    _iso(ts),
                ),
            )

            if matching_grant is not None:
                self._conn.execute(
                    "UPDATE grants SET uses = uses + 1 WHERE grant_id = ?",
                    (grant_id,),
                )
                self._conn.execute(
                    """
                    INSERT INTO grant_uses (use_id, grant_id, user_id, action_id, used_day, used_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"use_{uuid.uuid4().hex[:12]}",
                        grant_id,
                        user_id,
                        action_id,
                        _utc_day(ts),
                        _iso(ts),
                    ),
                )

            action = self._row_to_action(self._get_action_row(action_id))  # type: ignore[arg-type]

        if matching_grant is not None:
            executed = self._persist_execution(action, ts, release_lock=claimed_auto_lock)
            if executed["status"] == "executed":
                self._emit_card_ready(
                    kind="done_for_you",
                    action=executed,
                    why_mine=f"Covered by standing permission {matching_grant['grant_id']}",
                    expires_at=executed["undo_until"],
                    ts=ts,
                )
            return executed

        self._emit("action.proposed", dict(action), ts=ts)
        self._emit_card_ready(
            kind="approval",
            action=action,
            why_mine="Needs your approval",
            expires_at=action["ttl"],
            ts=ts,
        )
        return action

    # ---- Deep Agents thread_id interrupt/resume hooks ----

    def register_resume_handler(self, callback: ResumeHandler) -> None:
        """Register a callback invoked as callback(thread_id, updated_action) on thread resume."""
        with self._lock:
            self._resume_handlers.append(callback)

    def list_thread_resumes(self, thread_id: str | None = None) -> list[dict[str, Any]]:
        """Return persisted thread resume records in creation order, optionally filtered by thread_id."""
        with self._lock:
            if thread_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM thread_resumes ORDER BY rowid ASC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM thread_resumes WHERE thread_id = ? ORDER BY rowid ASC",
                    (thread_id,),
                ).fetchall()
            return [
                {
                    "resume_id": r["resume_id"],
                    "thread_id": r["thread_id"],
                    "action_id": r["action_id"],
                    "status": r["status"],
                    "receipt": json.loads(r["receipt_json"]) if r["receipt_json"] is not None else None,
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    @staticmethod
    def build_interrupt_resume_payload(action: dict[str, Any]) -> dict[str, Any]:
        """Return stored receipt payload for an interrupted Deep Agents thread."""
        return build_interrupt_resume_payload(action)

    def _record_and_notify_thread_resume(self, action: dict[str, Any], ts: datetime) -> None:
        thread_id = action.get("thread_id")
        if not isinstance(thread_id, str) or not thread_id.strip():
            return
        if action.get("status") not in ("executed", "rejected", "failed"):
            return

        resume_id = f"res_{uuid.uuid4().hex[:12]}"
        receipt = action.get("receipt")
        receipt_json = json.dumps(receipt, sort_keys=True) if receipt is not None else None

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO thread_resumes (resume_id, thread_id, action_id, status, receipt_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        resume_id,
                        thread_id,
                        action["action_id"],
                        action["status"],
                        receipt_json,
                        _iso(ts),
                    ),
                )
            handlers = list(self._resume_handlers)

        snapshot = dict(action)
        for handler in handlers:
            handler(thread_id, snapshot)

    # ---- MCP App one-time card nonces & card_decide ----

    def issue_card_nonce(
        self,
        user_id: str,
        action_id: str,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        now: datetime | None = None,
    ) -> str:
        """Issue a single-use nonce bound to a proposed action, user, and plan_hash."""
        ts = _utc_now(now)
        with self._lock:
            row = self._get_action_row(action_id)
            if row is None:
                raise KeyError(f"Unknown action_id: {action_id}")
            if row["user_id"] != user_id:
                raise PermissionError("Action belongs to a different user")
            if row["status"] != "proposed":
                raise ValueError(f"Action is already {row['status']}")

            nonce = secrets.token_urlsafe(24)
            expires_at = _iso(ts + timedelta(seconds=ttl_seconds))
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO card_nonces (nonce, user_id, action_id, plan_hash, expires_at, used_at)
                    VALUES (?, ?, ?, ?, ?, NULL)
                    """,
                    (nonce, user_id, action_id, row["plan_hash"], expires_at),
                )
            return nonce

    def list_pending_approvals(
        self,
        user_id: str,
        *,
        include_card_meta: bool = False,
        now: datetime | None = None,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        self.expire_stale(now=now)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM actions WHERE user_id = ? AND status = 'proposed' ORDER BY created_at ASC, action_id ASC",
                (user_id,),
            ).fetchall()
            pending = [self._row_to_action(r) for r in rows]
            if not include_card_meta:
                return pending
            return {
                "actions": pending,
                "_meta": {
                    "card_nonces": {
                        a["action_id"]: self.issue_card_nonce(user_id, a["action_id"], now=now)
                        for a in pending
                    }
                },
            }

    def card_decide(
        self,
        action_id: str,
        choice: str,
        *,
        card_nonce: str,
        user_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """MCP App card-only decision handler using single-use nonce verification."""
        if choice not in ("approve", "reject"):
            raise PermissionError(
                "Only single-action approve or reject is allowed on an MCP card; edit and grants open the web app"
            )

        ts = _utc_now(now)
        with self._lock:
            if not isinstance(card_nonce, str) or not card_nonce:
                raise PermissionError("Invalid card_nonce")

            nonce_row = self._conn.execute(
                "SELECT * FROM card_nonces WHERE nonce = ?",
                (card_nonce,),
            ).fetchone()
            if nonce_row is None:
                raise PermissionError("Unknown card_nonce")
            if nonce_row["used_at"] is not None:
                raise PermissionError("card_nonce has already been used")
            if nonce_row["action_id"] != action_id:
                raise PermissionError("card_nonce does not match action_id")
            if user_id is not None and nonce_row["user_id"] != user_id:
                raise PermissionError("card_nonce belongs to a different user")

            action_row = self._get_action_row(action_id)
            if action_row is None:
                raise KeyError(f"Unknown action_id: {action_id}")
            if nonce_row["plan_hash"] != action_row["plan_hash"]:
                raise PermissionError("card_nonce plan_hash mismatch")

            if ts > _parse_iso(nonce_row["expires_at"]):
                raise TimeoutError("card_nonce has expired")

            with self._conn:
                cur = self._conn.execute(
                    "UPDATE card_nonces SET used_at = ? WHERE nonce = ? AND used_at IS NULL",
                    (_iso(ts), card_nonce),
                )
                if cur.rowcount != 1:
                    raise PermissionError("card_nonce has already been used")

            return self.decide(
                action_id,
                choice,
                plan_hash=nonce_row["plan_hash"],
                user_id=nonce_row["user_id"],
                now=ts,
            )

    def expire_stale(self, *, now: datetime | None = None) -> int:
        """Expire unanswered proposed actions past TTL and grants past expires_at."""
        ts = _utc_now(now)
        expired_actions: list[dict[str, Any]] = []
        expired_grants: list[dict[str, Any]] = []

        with self._lock, self._conn:
            action_rows = self._conn.execute(
                "SELECT * FROM actions WHERE status = 'proposed'"
            ).fetchall()
            for row in action_rows:
                if ts > _parse_iso(row["ttl"]):
                    self._conn.execute(
                        "UPDATE actions SET status = 'expired' WHERE action_id = ?",
                        (row["action_id"],),
                    )
                    updated = self._row_to_action(self._get_action_row(row["action_id"]))  # type: ignore[arg-type]
                    expired_actions.append(updated)

            grant_rows = self._conn.execute(
                "SELECT * FROM grants WHERE revoked_at IS NULL AND expired_at IS NULL"
            ).fetchall()
            for row in grant_rows:
                if ts >= _parse_iso(row["expires_at"]):
                    self._conn.execute(
                        "UPDATE grants SET expired_at = ? WHERE grant_id = ?",
                        (_iso(ts), row["grant_id"]),
                    )
                    expired_grants.append(self._row_to_grant(row))

        for action in expired_actions:
            self._emit("action.expired", dict(action), ts=ts)
        for grant in expired_grants:
            self._emit(
                "grant.changed",
                {
                    "grant_id": grant["grant_id"],
                    "user_id": grant["user_id"],
                    "action_type": grant["action_type"],
                    "change": "expired",
                },
                ts=ts,
            )

        return len(expired_actions) + len(expired_grants)

    def decide(
        self,
        action_id: str,
        choice: str,
        *,
        plan_hash: str,
        user_id: str,
        edits: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Web-shell-only decision handler. Verifies user, preview hash, TTL, and atomic claim."""
        ts = _utc_now(now)

        with self._lock:
            row = self._get_action_row(action_id)
            if row is None:
                raise KeyError(f"Unknown action_id: {action_id}")
            action = self._row_to_action(row)
            saved_scope = json.loads(row["scope_json"]) if row["scope_json"] is not None else None

            if action["user_id"] != user_id:
                raise PermissionError("Action belongs to a different user")
            if action["plan_hash"] != plan_hash:
                raise ValueError("Preview hash mismatch; preview again before approving")

            # Idempotent retry ONLY when this exact action already executed.
            if choice == "approve" and action["status"] == "executed":
                return action

            if action["status"] != "proposed":
                raise ValueError(f"Action is already {action['status']}")

            # Always enforce TTL BEFORE checking cached receipts so expired proposals never bypass expiry.
            if ts > _parse_iso(action["ttl"]):
                with self._conn:
                    self._conn.execute(
                        "UPDATE actions SET status = 'expired' WHERE action_id = ? AND status = 'proposed'",
                        (action_id,),
                    )
                action["status"] = "expired"
                self._emit("action.expired", dict(action), ts=ts)
                raise TimeoutError("Approval expired after TTL; preview again")

            if choice == "reject":
                with self._conn:
                    cur = self._conn.execute(
                        "UPDATE actions SET status = 'rejected', decided_by = 'person' WHERE action_id = ? AND status = 'proposed'",
                        (action_id,),
                    )
                    if cur.rowcount != 1:
                        latest = self._row_to_action(self._get_action_row(action_id))  # type: ignore[arg-type]
                        raise ValueError(f"Action is already {latest['status']}")
                action["status"] = "rejected"
                action["decided_by"] = "person"
                self._emit("action.rejected", dict(action), ts=ts)
                self._record_and_notify_thread_resume(action, ts)
                return action

            if choice == "edit":
                with self._conn:
                    cur = self._conn.execute(
                        "UPDATE actions SET status = 'rejected', decided_by = 'person' WHERE action_id = ? AND status = 'proposed'",
                        (action_id,),
                    )
                    if cur.rowcount != 1:
                        latest = self._row_to_action(self._get_action_row(action_id))  # type: ignore[arg-type]
                        raise ValueError(f"Action is already {latest['status']}")
                action["status"] = "rejected"
                action["decided_by"] = "person"
                self._emit("action.rejected", dict(action), ts=ts)
                new_payload = {**action["payload"], **(edits or {})}
                return self.propose_action(
                    user_id,
                    type=action["type"],
                    tier=action["tier"],
                    payload=new_payload,
                    preview=action["preview"],
                    goal_id=action["goal_id"],
                    plan_id=action["plan_id"],
                    undo_of=action["undo_of"],
                    proposed_by=action["proposed_by"],
                    scope=saved_scope,
                    thread_id=action["thread_id"],
                    now=ts,
                )

            if choice != "approve":
                raise ValueError(f"Unsupported choice: {choice}")

            approved_at = _iso(ts)
            reused_action: dict[str, Any] | None = None
            try:
                with self._conn:
                    # Re-check active non-undone receipt only after TTL passed.
                    receipt_row = self._conn.execute(
                        "SELECT receipt_json FROM receipts_by_hash WHERE plan_hash = ?",
                        (plan_hash,),
                    ).fetchone()
                    if receipt_row is not None:
                        stored_receipt = json.loads(receipt_row["receipt_json"])
                        undo_until = _compute_undo_until(ts, action["payload"])
                        cur = self._conn.execute(
                            """
                            UPDATE actions
                            SET status = 'executed', approved_at = ?, decided_by = 'person',
                                receipt_json = ?, undo_until = ?
                            WHERE action_id = ? AND status = 'proposed' AND plan_hash = ?
                            """,
                            (approved_at, receipt_row["receipt_json"], undo_until, action_id, plan_hash),
                        )
                        if cur.rowcount != 1:
                            latest = self._row_to_action(self._get_action_row(action_id))  # type: ignore[arg-type]
                            if latest["status"] == "executed":
                                return latest
                            raise ValueError(f"Action is already {latest['status']}")
                        action["approved_at"] = approved_at
                        action["decided_by"] = "person"
                        action["receipt"] = stored_receipt
                        action["status"] = "executed"
                        action["undo_until"] = undo_until
                        reused_action = dict(action)
                    else:
                        # Atomic compare-and-swap claim in SQLite BEFORE releasing lock or running executor.
                        cur = self._conn.execute(
                            """
                            UPDATE actions
                            SET status = 'approved', approved_at = ?, decided_by = 'person'
                            WHERE action_id = ? AND status = 'proposed' AND plan_hash = ?
                            """,
                            (approved_at, action_id, plan_hash),
                        )
                        if cur.rowcount != 1:
                            latest = self._row_to_action(self._get_action_row(action_id))  # type: ignore[arg-type]
                            if latest["status"] == "executed":
                                return latest
                            raise ValueError(f"Action is already {latest['status']}")

                        # Claim per-plan_hash execution lock so two identical proposals cannot race.
                        self._conn.execute(
                            "INSERT INTO execution_locks (plan_hash, action_id, claimed_at) VALUES (?, ?, ?)",
                            (plan_hash, action_id, approved_at),
                        )
            except sqlite3.IntegrityError as exc:
                raise ValueError("Execution for this preview hash is already in progress") from exc

            if reused_action is None:
                action["status"] = "approved"
                action["approved_at"] = approved_at
                action["decided_by"] = "person"

        if reused_action is not None:
            self._record_and_notify_thread_resume(reused_action, ts)
            return reused_action

        updated = self._persist_execution(action, ts, release_lock=True)
        self._record_and_notify_thread_resume(updated, ts)
        return updated

    def decide_bundle(
        self,
        action_ids: Iterable[str],
        *,
        approved_ids: Iterable[str],
        plan_hashes: dict[str, str],
        user_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Decide a bundle of proposed actions: only approved_ids execute; unticked ones are rejected."""
        ts = _utc_now(now)
        ordered_ids = list(action_ids)
        approved_set = set(approved_ids)
        if not approved_set.issubset(set(ordered_ids)):
            raise ValueError("approved_ids must be a subset of action_ids")

        with self._lock:
            for aid in ordered_ids:
                row = self._get_action_row(aid)
                if row is None:
                    raise KeyError(f"Unknown action_id: {aid}")
                action = self._row_to_action(row)
                if action["user_id"] != user_id:
                    raise PermissionError("Action belongs to a different user")

                if aid in approved_set:
                    if plan_hashes.get(aid) != action["plan_hash"]:
                        raise ValueError("Preview hash mismatch; preview again before approving")
                elif aid in plan_hashes and plan_hashes[aid] != action["plan_hash"]:
                    raise ValueError("Preview hash mismatch; preview again before approving")

                if action["status"] != "proposed":
                    raise ValueError(f"Action is already {action['status']}")
                if ts > _parse_iso(action["ttl"]):
                    with self._conn:
                        self._conn.execute(
                            "UPDATE actions SET status = 'expired' WHERE action_id = ?",
                            (aid,),
                        )
                    action["status"] = "expired"
                    self._emit("action.expired", dict(action), ts=ts)
                    raise TimeoutError("Approval expired after TTL; preview again")

        executed: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        all_actions: list[dict[str, Any]] = []

        for aid in ordered_ids:
            action = self.get_action(aid)
            assert action is not None
            if aid in approved_set:
                res = self.decide(
                    aid,
                    "approve",
                    plan_hash=plan_hashes[aid],
                    user_id=user_id,
                    now=ts,
                )
                executed.append(res)
            else:
                res = self.decide(
                    aid,
                    "reject",
                    plan_hash=action["plan_hash"],
                    user_id=user_id,
                    now=ts,
                )
                rejected.append(res)
            all_actions.append(res)

        return {
            "executed": executed,
            "rejected": rejected,
            "actions": all_actions,
        }

    def undo(
        self,
        action_id: str,
        *,
        user_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Undo an executed action owned by user_id within its undo window; invalidate cached receipt."""
        if not isinstance(user_id, str) or not user_id.strip():
            raise PermissionError("Authenticated user_id is required to undo an action")

        ts = _utc_now(now)
        pause_event_payload: dict[str, Any] | None = None

        with self._lock:
            row = self._get_action_row(action_id)
            if row is None:
                raise KeyError(f"Unknown action_id: {action_id}")
            action = self._row_to_action(row)
            if action["user_id"] != user_id:
                raise PermissionError("Action belongs to a different user")
            if action["status"] != "executed":
                raise ValueError("Only executed actions can be undone")
            if action.get("undo_until") and ts > _parse_iso(action["undo_until"]):
                raise TimeoutError("Undo window has passed")

            # Atomically claim the undo transition so concurrent undo calls cannot double-undo.
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE actions SET status = 'undoing' WHERE action_id = ? AND user_id = ? AND status = 'executed'",
                    (action_id, user_id),
                )
                if cur.rowcount != 1:
                    raise ValueError("Only executed actions can be undone")

        try:
            exec_undo: dict[str, Any] | None = None
            if self._undo_executor is not None:
                raw_undo = self._undo_executor(dict(action), action.get("receipt"))
                exec_undo = dict(raw_undo) if isinstance(raw_undo, dict) else {"result": raw_undo}
        except BaseException:
            with self._lock, self._conn:
                self._conn.execute(
                    "UPDATE actions SET status = 'executed' WHERE action_id = ? AND status = 'undoing'",
                    (action_id,),
                )
            raise

        undo_id = f"und_{uuid.uuid4().hex[:12]}"
        undo_receipt: dict[str, Any] = {
            **(exec_undo or {}),
            "undo_id": undo_id,
            "action_id": action_id,
            "undo_of": action_id,
            "plan_hash": action["plan_hash"],
            "undone_at": _iso(ts),
            "ok": bool(exec_undo.get("ok", True)) if exec_undo is not None else True,
        }
        if exec_undo is not None:
            undo_receipt["executor_undo"] = exec_undo

        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE actions SET status = 'undone' WHERE action_id = ?",
                    (action_id,),
                )
                # Invalidate cached receipt so a fresh identical proposal actually executes.
                self._conn.execute(
                    "DELETE FROM receipts_by_hash WHERE plan_hash = ?",
                    (action["plan_hash"],),
                )
                self._conn.execute(
                    """
                    INSERT INTO undo_events (undo_id, action_id, user_id, grant_id, undone_at, receipt_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        undo_id,
                        action_id,
                        action["user_id"],
                        action.get("grant_id"),
                        _iso(ts),
                        json.dumps(undo_receipt, sort_keys=True),
                    ),
                )

                grant_id = action.get("grant_id")
                if grant_id:
                    window_start = ts - timedelta(days=AUTO_PAUSE_WINDOW_DAYS)
                    undo_rows = self._conn.execute(
                        "SELECT undone_at FROM undo_events WHERE grant_id = ?",
                        (grant_id,),
                    ).fetchall()
                    recent_count = sum(
                        1 for r in undo_rows if window_start <= _parse_iso(r["undone_at"]) <= ts
                    )
                    if recent_count >= AUTO_PAUSE_UNDO_THRESHOLD:
                        grant_row = self._get_grant_row(grant_id)
                        if (
                            grant_row is not None
                            and grant_row["paused_at"] is None
                            and grant_row["revoked_at"] is None
                        ):
                            self._conn.execute(
                                "UPDATE grants SET paused_at = ? WHERE grant_id = ?",
                                (_iso(ts), grant_id),
                            )
                            pause_event_payload = {
                                "grant_id": grant_id,
                                "user_id": grant_row["user_id"],
                                "action_type": grant_row["action_type"],
                                "change": "paused",
                            }

            updated = self._row_to_action(self._get_action_row(action_id))  # type: ignore[arg-type]
            updated["undo_receipt"] = undo_receipt

        self._emit("action.undone", dict(updated), ts=ts)
        if pause_event_payload is not None:
            self._emit("grant.changed", pause_event_payload, ts=ts)
        return updated

    # ---- Standing permissions (Grants) ----

    def create_grant(
        self,
        user_id: str,
        action_type: str,
        scope: dict[str, Any],
        limits: dict[str, Any] | None = None,
        expires_at: str | None = None,
        *,
        tier: str = "A",
        created_via: str = "web_app",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Web-shell-only standing permission creator."""
        if created_via != "web_app":
            raise PermissionError("Grants can only be created via web_app")
        if _is_forbidden_action(action_type, tier):
            raise PermissionError("We never submit forms or pay anything")
        if tier not in ("A", "S"):
            raise ValueError(f"Standing permissions are only allowed for tier A or S, got {tier!r}")

        ts = _utc_now(now)
        scope, merged_limits, resolved_expires_at = _validate_grant_inputs(scope, limits, expires_at, ts)
        grant_id = f"grt_{uuid.uuid4().hex[:12]}"
        scope_copy = json.loads(json.dumps(scope))

        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO grants (
                    grant_id, user_id, action_type, tier, scope_json, limits_json,
                    expires_at, created_at, created_via, revoked_at, paused_at, expired_at, uses
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    grant_id,
                    user_id,
                    action_type,
                    tier,
                    json.dumps(scope_copy, sort_keys=True),
                    json.dumps(merged_limits, sort_keys=True),
                    resolved_expires_at,
                    _iso(ts),
                    created_via,
                    None,
                    None,
                    None,
                    0,
                ),
            )
            grant = self._row_to_grant(self._get_grant_row(grant_id))  # type: ignore[arg-type]

        self._emit(
            "grant.changed",
            {
                "grant_id": grant_id,
                "user_id": user_id,
                "action_type": action_type,
                "change": "created",
            },
            ts=ts,
        )
        return grant

    def list_grants(self, user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM grants WHERE user_id = ? ORDER BY created_at ASC, grant_id ASC",
                (user_id,),
            ).fetchall()
            return [self._row_to_grant(r) for r in rows]

    def revoke_grant(
        self,
        grant_id: str,
        *,
        user_id: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        with self._lock:
            row = self._get_grant_row(grant_id)
            if row is None:
                raise KeyError(f"Unknown grant_id: {grant_id}")
            if user_id is not None and row["user_id"] != user_id:
                raise PermissionError("Grant belongs to a different user")
            with self._conn:
                self._conn.execute(
                    "UPDATE grants SET revoked_at = ? WHERE grant_id = ?",
                    (_iso(ts), grant_id),
                )
            grant = self._row_to_grant(self._get_grant_row(grant_id))  # type: ignore[arg-type]

        self._emit(
            "grant.changed",
            {
                "grant_id": grant_id,
                "user_id": grant["user_id"],
                "action_type": grant["action_type"],
                "change": "revoked",
            },
            ts=ts,
        )
        return grant


class InMemoryLedger(SQLiteLedger):
    """In-memory SQLite ledger so teammates and other modules can test right away."""

    def __init__(
        self,
        *,
        executor: ExecutorFn | None = None,
        undo_executor: UndoExecutorFn | None = None,
    ) -> None:
        super().__init__(db_path=":memory:", executor=executor, undo_executor=undo_executor)


# Default module-level ledger instance used by service.py
DEFAULT_LEDGER = InMemoryLedger()
