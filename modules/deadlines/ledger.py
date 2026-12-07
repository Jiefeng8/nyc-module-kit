"""In-memory stub for the shared approval ledger (Track A).

Every team proposes actions here. Nothing runs without either:
1. The user approving the exact preview hash before the 15-minute TTL expires, OR
2. A live standing permission (Grant) created by the user in the web app.

TODO (Track A):
- Persist to SQLite locally (and DynamoDB on AWS).
- Add standing-permission auto-execution checks (3/day per grant, 10/day per user,
  auto-pause after 2 undos in 7 days).
- Add real executors (tier A reminder, tier L file save, tier D Gmail/calendar draft).
- Publish action.<status> and grant.changed events once foundation/bus.py lands.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import uuid
from typing import Any

DEFAULT_TTL_SECONDS = 900  # 15 minutes
DEFAULT_UNDO_HOURS = 24


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def compute_plan_hash(user_id: str, action_type: str, tier: str, payload: dict[str, Any], preview: str) -> str:
    """Deterministic fingerprint binding an approval to the exact preview shown."""
    canonical = json.dumps(
        {"user_id": user_id, "type": action_type, "tier": tier, "payload": payload, "preview": preview},
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class InMemoryLedger:
    """Simple local ledger so teammates and other modules can test right away."""

    def __init__(self) -> None:
        self.actions: dict[str, dict[str, Any]] = {}
        self.receipts_by_hash: dict[str, dict[str, Any]] = {}
        self.grants: dict[str, dict[str, Any]] = {}
        self.paused_users: set[str] = set()
        self.global_kill_switch: bool = False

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
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        action_id = f"act_{uuid.uuid4().hex[:12]}"
        action = {
            "action_id": action_id,
            "plan_hash": compute_plan_hash(user_id, type, tier, payload, preview),
            "user_id": user_id,
            "goal_id": goal_id,
            "plan_id": plan_id,
            "tier": tier,
            "type": type,
            "payload": payload,
            "preview": preview,
            "status": "proposed",
            "approved_at": None,
            "ttl": _iso(ts + timedelta(seconds=ttl_seconds)),
            "receipt": None,
            "undo_of": undo_of,
            "thread_id": None,
            "decided_by": None,
            "grant_id": None,
            "undo_until": None,
            "proposed_by": proposed_by,
        }
        self.actions[action_id] = action
        return dict(action)

    def list_pending_approvals(self, user_id: str, *, now: datetime | None = None) -> list[dict[str, Any]]:
        self.expire_stale(now=now)
        return [
            dict(a)
            for a in self.actions.values()
            if a["user_id"] == user_id and a["status"] == "proposed"
        ]

    def expire_stale(self, *, now: datetime | None = None) -> int:
        ts = _utc_now(now)
        expired_count = 0
        for action in self.actions.values():
            if action["status"] == "proposed" and ts > _parse_iso(action["ttl"]):
                action["status"] = "expired"
                expired_count += 1
        return expired_count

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
        """Web-shell-only decision handler. Verifies user, preview hash, and TTL."""
        ts = _utc_now(now)
        action = self.actions.get(action_id)
        if action is None:
            raise KeyError(f"Unknown action_id: {action_id}")
        if action["user_id"] != user_id:
            raise PermissionError("Action belongs to a different user")
        if action["plan_hash"] != plan_hash:
            raise ValueError("Preview hash mismatch; preview again before approving")

        # Idempotent retry: if this hash already ran, return its stored receipt.
        if choice == "approve" and action["plan_hash"] in self.receipts_by_hash:
            action["receipt"] = self.receipts_by_hash[action["plan_hash"]]
            action["status"] = "executed"
            return dict(action)

        if action["status"] != "proposed":
            raise ValueError(f"Action is already {action['status']}")
        if ts > _parse_iso(action["ttl"]):
            action["status"] = "expired"
            raise TimeoutError("Approval expired after TTL; preview again")

        if choice == "reject":
            action["status"] = "rejected"
            action["decided_by"] = "person"
            return dict(action)

        if choice == "edit":
            action["status"] = "rejected"
            new_payload = {**action["payload"], **(edits or {})}
            return self.propose_action(
                user_id,
                type=action["type"],
                tier=action["tier"],
                payload=new_payload,
                preview=action["preview"],
                goal_id=action["goal_id"],
                plan_id=action["plan_id"],
                now=ts,
            )

        if choice != "approve":
            raise ValueError(f"Unsupported choice: {choice}")

        action["status"] = "approved"
        action["approved_at"] = _iso(ts)
        action["decided_by"] = "person"

        # Stub executor: only the ledger invokes execution and writes a receipt.
        receipt = {
            "action_id": action_id,
            "plan_hash": plan_hash,
            "executed_at": _iso(ts),
            "executor": "stub",
            "ok": True,
        }
        self.receipts_by_hash[plan_hash] = receipt
        action["receipt"] = receipt
        action["status"] = "executed"
        action["undo_until"] = _iso(ts + timedelta(hours=DEFAULT_UNDO_HOURS))
        return dict(action)

    def undo(self, action_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        action = self.actions.get(action_id)
        if action is None:
            raise KeyError(f"Unknown action_id: {action_id}")
        if action["status"] != "executed":
            raise ValueError("Only executed actions can be undone")
        if action.get("undo_until") and ts > _parse_iso(action["undo_until"]):
            raise TimeoutError("Undo window has passed")
        action["status"] = "undone"
        return dict(action)

    def create_grant(
        self,
        user_id: str,
        action_type: str,
        scope: dict[str, Any],
        limits: dict[str, Any],
        expires_at: str,
        *,
        tier: str = "A",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Web-shell-only standing permission creator."""
        ts = _utc_now(now)
        grant_id = f"grt_{uuid.uuid4().hex[:12]}"
        grant = {
            "grant_id": grant_id,
            "user_id": user_id,
            "action_type": action_type,
            "tier": tier,
            "scope": scope,
            "limits": {"max_per_day": 3, **limits},
            "expires_at": expires_at,
            "created_at": _iso(ts),
            "created_via": "web_app",
            "revoked_at": None,
            "paused_at": None,
            "uses": 0,
        }
        self.grants[grant_id] = grant
        return dict(grant)

    def list_grants(self, user_id: str) -> list[dict[str, Any]]:
        return [dict(g) for g in self.grants.values() if g["user_id"] == user_id]

    def revoke_grant(self, grant_id: str, *, now: datetime | None = None) -> dict[str, Any]:
        grant = self.grants.get(grant_id)
        if grant is None:
            raise KeyError(f"Unknown grant_id: {grant_id}")
        grant["revoked_at"] = _iso(_utc_now(now))
        return dict(grant)

    def pause_autonomy(self, user_id: str, paused: bool) -> dict[str, Any]:
        if paused:
            self.paused_users.add(user_id)
        else:
            self.paused_users.discard(user_id)
        return {"user_id": user_id, "paused": paused}


# Default module-level ledger instance used by service.py
DEFAULT_LEDGER = InMemoryLedger()
