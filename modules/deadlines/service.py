"""Module entry point loaded by the shared FastAPI host (plan/SHARED.md §5.2).

Keep top-level imports to the Python standard library and foundation/ only so
CI can import this file with no installed packages and no API keys.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from .cards_render import (
        approval_text_fallback,
        hearing_text_fallback,
        mask_summons_number,
        redact_third_party_names,
    )
    from .ledger import DEFAULT_LEDGER
    from .packets import approved_packet_pdf, render_packet
    from .playbooks import (
        deadlines_for,
        dispatch_deadline_event,
        hearing_plan,
        reserve_deadline_events,
        reserve_missed_hearing_notifications,
        run_playbook,
        withdraw_watch_consent,
    )
    from .verify_summons import verify_summons
except ImportError:
    from cards_render import (
        approval_text_fallback,
        hearing_text_fallback,
        mask_summons_number,
        redact_third_party_names,
    )
    from ledger import DEFAULT_LEDGER
    from packets import approved_packet_pdf, render_packet
    from playbooks import (
        deadlines_for,
        dispatch_deadline_event,
        hearing_plan,
        reserve_deadline_events,
        reserve_missed_hearing_notifications,
        run_playbook,
        withdraw_watch_consent,
    )
    from verify_summons import verify_summons


_OATH_DATASET_ID = "jz4z-kudi"
_OATH_SOURCE_ID = "oath-hearings"
_SENSITIVE_SUBSCRIPTION_KEYS = frozenset({"summons", "summons_number", "bbl", "bin"})
_WATCH_PROVIDER: Callable[[], Any] | None = None


def _resolve_now_utc(now: str | datetime | date | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if isinstance(now, date):
        return datetime(now.year, now.month, now.day, 12, 0, tzinfo=timezone.utc)
    if isinstance(now, str) and now.strip():
        text = now.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    raise ValueError("now must be an ISO timestamp, datetime, date, or None")


def _ny_date(dt: datetime) -> date:
    try:
        return dt.astimezone(ZoneInfo("America/New_York")).date()
    except ZoneInfoNotFoundError:
        return dt.astimezone(timezone(timedelta(hours=-5))).date()


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def configure_watch_provider(provider: Callable[[], Any] | None) -> None:
    """Register an authenticated host watch provider for scheduled due-event dispatch."""
    global _WATCH_PROVIDER
    _WATCH_PROVIDER = provider


# ---- Exposed tool functions (names fixed in plan/SHARED.md §7) ----

def propose_action(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return DEFAULT_LEDGER.propose_action(*args, **kwargs)


def list_pending_approvals(
    user_id: str,
    *,
    include_card_meta: bool = False,
) -> list[dict[str, Any]] | dict[str, Any]:
    return DEFAULT_LEDGER.list_pending_approvals(user_id, include_card_meta=include_card_meta)


def decide(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Web app shell only; never exposed to models or MCP."""
    return DEFAULT_LEDGER.decide(*args, **kwargs)


def card_decide(
    action_id: str,
    choice: str,
    *,
    card_nonce: str,
    user_id: str | None = None,
) -> dict[str, Any]:
    """MCP App card-only decision endpoint using one-time nonce verification."""
    return DEFAULT_LEDGER.card_decide(
        action_id,
        choice,
        card_nonce=card_nonce,
        user_id=user_id,
    )


def create_grant(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Web app shell only; never exposed to models or MCP."""
    return DEFAULT_LEDGER.create_grant(*args, **kwargs)


def list_grants(user_id: str) -> list[dict[str, Any]]:
    return DEFAULT_LEDGER.list_grants(user_id)


def revoke_grant(grant_id: str, *, user_id: str | None = None) -> dict[str, Any]:
    return DEFAULT_LEDGER.revoke_grant(grant_id, user_id=user_id)


def pause_autonomy(user_id: str, paused: bool) -> dict[str, Any]:
    return DEFAULT_LEDGER.pause_autonomy(user_id, paused)


def undo(action_id: str, *, user_id: str) -> dict[str, Any]:
    return DEFAULT_LEDGER.undo(action_id, user_id=user_id)


# ---- Event handlers (topics fixed in plan/SHARED.md §8) ----

def _extract_summons_from_goal_match(
    change: dict[str, Any],
    subscription: dict[str, Any],
) -> str | None:
    fields = change.get("fields") if isinstance(change.get("fields"), dict) else {}
    for key in ("summons_number", "ticket_number"):
        val = fields.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    place_keys = change.get("place_keys")
    if isinstance(place_keys, list):
        for item in place_keys:
            if isinstance(item, dict) and item.get("type") in ("summons", "summons_number"):
                val = item.get("value")
                if isinstance(val, str) and val.strip():
                    return val.strip()
    if subscription.get("key_type") in ("summons", "summons_number"):
        val = subscription.get("key_value")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def on_goal_match(
    payload: dict[str, Any],
    *,
    ledger_instance: Any = None,
    now: str | datetime | date | None = None,
) -> dict[str, Any] | None:
    """Handle a matched OATH row from Home & Housing's matcher (plan/SHARED.md §8)."""
    if not isinstance(payload, dict):
        return None
    change = payload.get("change")
    subscription = payload.get("subscription")
    if not isinstance(change, dict) or not isinstance(subscription, dict):
        return None

    dataset_id = str(change.get("dataset_id") or "").strip().lower()
    source_id = str(change.get("source_id") or "").strip().lower()
    if dataset_id != _OATH_DATASET_ID and source_id != _OATH_SOURCE_ID:
        return None

    owner = subscription.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        return None
    user_id = owner.strip()

    try:
        now_dt = _resolve_now_utc(now)
    except ValueError:
        return None

    key_type = str(subscription.get("key_type") or "").strip().lower()
    requires_consent = bool(subscription.get("sensitive")) or key_type in _SENSITIVE_SUBSCRIPTION_KEYS
    if requires_consent:
        consent_dt = _parse_iso_utc(subscription.get("consent_at"))
        if consent_dt is None or consent_dt > now_dt:
            return None
        raw_expires = subscription.get("expires_at")
        if raw_expires is not None:
            expires_dt = _parse_iso_utc(raw_expires)
            if expires_dt is None or expires_dt <= now_dt:
                return None

    safe_change = redact_third_party_names(change)
    fields = safe_change.get("fields") if isinstance(safe_change.get("fields"), dict) else {}
    raw_summons = _extract_summons_from_goal_match(safe_change, subscription)
    masked_summons = mask_summons_number(raw_summons)
    change_kind = str(safe_change.get("change") or "").strip().lower()
    status_upper = str(fields.get("hearing_status") or fields.get("status") or "").strip().upper()
    target_ledger = ledger_instance if ledger_instance is not None else DEFAULT_LEDGER

    if change_kind == "removed" or status_upper in {"DEFAULTED", "MISSED"}:
        card_id = f"crd_{uuid.uuid4().hex[:12]}"
        change_id = safe_change.get("change_id")
        if change_kind == "removed":
            title = (
                f"OATH record removed for summons {masked_summons} (unofficial summary of public records)"
                if raw_summons
                else "OATH hearing record removed from latest snapshot (unofficial summary of public records)"
            )
            why_mine = (
                "A watched OATH Hearings Division record is no longer present in the latest snapshot. "
                "Check your official OATH notice directly (unofficial summary of public records)."
            )
        else:
            title = (
                f"OATH default recorded for summons {masked_summons} (unofficial summary of public records)"
                if raw_summons
                else "OATH default recorded on watched item (unofficial summary of public records)"
            )
            why_mine = (
                "OATH records show a default. If you are the respondent, check your official default decision "
                "notice—any 75-day reopening window runs from mailing or hand delivery of that decision. "
                "OATH decides (unofficial summary of public records)."
            )
        card: dict[str, Any] = {
            "card_id": card_id,
            "user_id": user_id,
            "kind": "alert",
            "title": title,
            "why_mine": why_mine,
            "facts": [
                {
                    "kind": "oath_change",
                    "source": _OATH_DATASET_ID,
                    "value": {
                        "change": change_kind,
                        "status": status_upper or "UNKNOWN",
                        "summons_masked": masked_summons,
                    },
                    "known_at": safe_change.get("source_updated_at") or safe_change.get("observed_at"),
                }
            ],
            "action_ids": [],
            "priority": 1,
            "created_at": now_dt.isoformat().replace("+00:00", "Z"),
            "dedupe_key": f"goal_match:{change_id or card_id}",
        }
        return target_ledger.emit_event("card.ready", card, now=now_dt)

    if change_kind not in {"new", "changed"}:
        return None

    ny_today = _ny_date(now_dt)
    plan = hearing_plan(fields.get("hearing_date"), today=ny_today)
    if plan["hearing_on"] == "UNKNOWN":
        return None

    hearing_iso = plan["hearing_on"]
    prep_by = plan["prep_by"]
    scope = payload.get("scope") or {"kind": "calendar", "id": "hearings"}
    action_payload: dict[str, Any] = redact_third_party_names(
        {
            "kind": "hearing_reminder",
            "hearing_on": hearing_iso,
            "due_on": hearing_iso,
            "prep_by": prep_by,
            "summons_masked": masked_summons,
            "change_id": safe_change.get("change_id"),
            "sub_id": subscription.get("sub_id"),
        }
    )
    if date.fromisoformat(hearing_iso) >= ny_today:
        action_payload["event_start"] = f"{hearing_iso}T09:00:00Z"

    preview = (
        f"Add OATH hearing reminder for summons {masked_summons} on {hearing_iso} "
        "(unofficial summary of public records)"
    )
    return target_ledger.propose_action(
        user_id,
        type="calendar.create_event",
        tier="A",
        payload=action_payload,
        preview=preview,
        goal_id=subscription.get("goal_id"),
        plan_id=subscription.get("plan_id"),
        scope=scope,
    )


def on_report_verified(
    payload: dict[str, Any],
    *,
    ledger_instance: Any = None,
    now: str | datetime | date | None = None,
) -> dict[str, Any] | None:
    """Propose a Tier-A hearing reminder when a summons report with a sane hearing_date is verified."""
    if not isinstance(payload, dict) or payload.get("kind") != "summons":
        return None
    user_id = payload.get("user_id")
    if not isinstance(user_id, str) or not user_id.strip():
        return None

    try:
        now_dt = _resolve_now_utc(now)
    except ValueError:
        return None
    ny_today = _ny_date(now_dt)

    claim = payload.get("claim") if isinstance(payload.get("claim"), dict) else {}
    raw_hearing_date = payload.get("hearing_date") or claim.get("hearing_date")
    plan = hearing_plan(raw_hearing_date, today=ny_today)
    if plan["hearing_on"] == "UNKNOWN":
        return None

    subject_key = payload.get("subject_key") if isinstance(payload.get("subject_key"), dict) else {}
    raw_summons = (
        payload.get("summons_number")
        or claim.get("summons_number")
        or (subject_key.get("value") if subject_key.get("type") in ("summons", "summons_number") else None)
    )
    masked_summons = mask_summons_number(None if raw_summons is None else str(raw_summons))
    hearing_iso = plan["hearing_on"]
    prep_by = plan["prep_by"]
    scope = payload.get("scope") or {"kind": "calendar", "id": "hearings"}

    action_payload: dict[str, Any] = redact_third_party_names(
        {
            "kind": "hearing_reminder",
            "hearing_on": hearing_iso,
            "due_on": hearing_iso,
            "prep_by": prep_by,
            "summons_masked": masked_summons,
            "report_id": payload.get("report_id"),
            "verification_id": payload.get("verification_id"),
        }
    )
    if date.fromisoformat(hearing_iso) >= ny_today:
        action_payload["event_start"] = f"{hearing_iso}T09:00:00Z"

    preview = (
        f"Add OATH hearing reminder for summons {masked_summons} on {hearing_iso} "
        "(unofficial summary of public records)"
    )
    target_ledger = ledger_instance if ledger_instance is not None else DEFAULT_LEDGER
    return target_ledger.propose_action(
        user_id,
        type="calendar.create_event",
        tier="A",
        payload=action_payload,
        preview=preview,
        goal_id=payload.get("goal_id"),
        scope=scope,
    )


def on_report_contradicted(
    payload: dict[str, Any],
    *,
    ledger_instance: Any = None,
) -> dict[str, Any]:
    """Surface a disagreement card when OATH disagrees with a report (never proposes/executes)."""
    safe_payload = redact_third_party_names(payload if isinstance(payload, dict) else {})
    claim = safe_payload.get("claim") if isinstance(safe_payload.get("claim"), dict) else {}
    subject_key = safe_payload.get("subject_key") if isinstance(safe_payload.get("subject_key"), dict) else {}
    raw_summons = (
        safe_payload.get("summons_number")
        or claim.get("summons_number")
        or (subject_key.get("value") if subject_key.get("type") in ("summons", "summons_number") else None)
    )
    masked_summons = mask_summons_number(None if raw_summons is None else str(raw_summons))
    ts = datetime.now(timezone.utc)
    card_id = f"crd_{uuid.uuid4().hex[:12]}"
    report_id = safe_payload.get("report_id")

    title = (
        f"OATH disagreed on summons {masked_summons} (unofficial summary of public records)"
        if raw_summons
        else "OATH disagreed with report (unofficial summary of public records)"
    )
    facts_raw = safe_payload.get("facts") or safe_payload.get("sources") or []
    facts_clean = redact_third_party_names(facts_raw) if isinstance(facts_raw, list) else []

    card: dict[str, Any] = {
        "card_id": card_id,
        "user_id": str(safe_payload.get("user_id") or "unknown"),
        "kind": "report",
        "title": title,
        "why_mine": (
            "OATH Hearings Division record disagreed with the submitted report "
            "(unofficial summary of public records)."
        ),
        "facts": facts_clean,
        "action_ids": [],
        "priority": 1,
        "created_at": ts.isoformat().replace("+00:00", "Z"),
        "dedupe_key": f"report:{report_id or card_id}",
    }
    if report_id is not None:
        card["report_id"] = report_id
    if safe_payload.get("verification_id") is not None:
        card["verification_id"] = safe_payload["verification_id"]

    target_ledger = ledger_instance if ledger_instance is not None else DEFAULT_LEDGER
    return target_ledger.emit_event("card.ready", card, now=ts)


handlers = {
    "goal.match": on_goal_match,
    "report.verified": on_report_verified,
    "report.contradicted": on_report_contradicted,
}

# ---- Scheduled jobs ----

_EVENT_TOPIC_MAP = {
    "deadline.due": "deadline.due",
    "missed_hearing_notification": "deadlines.missed_hearing_notification",
    "default_notice_missing": "deadlines.default_notice_missing",
}


def dispatch_due_deadline_events(
    *,
    watches: Any = None,
    now: str | datetime | date | None = None,
    ledger_instance: Any = None,
    horizon_days: int = 1,
    limit: int = 100,
) -> dict[str, Any]:
    """Reserve and durably dispatch due deadline and missed-hearing events to the ledger bus."""
    resolved_watches = watches if watches is not None else (_WATCH_PROVIDER() if _WATCH_PROVIDER is not None else None)
    if not resolved_watches:
        return {"reserved": 0, "dispatched": 0, "failed": 0, "skipped": True}

    now_dt = _resolve_now_utc(now)
    now_iso = now_dt.isoformat().replace("+00:00", "Z")
    target_ledger = ledger_instance if ledger_instance is not None else DEFAULT_LEDGER

    due_events = reserve_deadline_events(resolved_watches, now=now_iso, horizon_days=horizon_days, limit=limit)
    missed_events = reserve_missed_hearing_notifications(resolved_watches, now=now_iso, limit=limit)
    all_events = [*due_events, *missed_events]

    dispatched = 0
    failed = 0

    def _accept(event: dict[str, Any]) -> bool:
        raw_topic = str(event.get("topic") or "deadline.due")
        topic = _EVENT_TOPIC_MAP.get(raw_topic, f"deadlines.{raw_topic}")
        safe_event = redact_third_party_names(event)
        target_ledger.emit_event(topic, safe_event, now=now_dt)
        return True

    for event in all_events:
        try:
            if dispatch_deadline_event(event, resolved_watches, now=now_iso, accept=_accept):
                dispatched += 1
            else:
                failed += 1
        except Exception:
            failed += 1

    return {
        "reserved": len(all_events),
        "dispatched": dispatched,
        "failed": failed,
        "skipped": False,
    }


jobs = [
    {
        "name": "deadlines.expire_approvals",
        "every": "5m",
        "run": DEFAULT_LEDGER.expire_stale,
    },
    {
        "name": "deadlines.dispatch_due_events",
        "every": "5m",
        "run": dispatch_due_deadline_events,
    },
]


def build_router(
    ledger_instance: Any = None,
    *,
    auth_dependency: Any = None,
) -> Any:
    """Build the FastAPI APIRouter lazily using authenticated session identities."""
    try:
        from fastapi import APIRouter, Depends, HTTPException, Request
    except ImportError:
        return None

    target_ledger = ledger_instance if ledger_instance is not None else DEFAULT_LEDGER
    api = APIRouter()

    def _default_session_user(request: Request) -> str:
        state = getattr(request, "state", None)
        uid = getattr(state, "user_id", None) if state is not None else None
        if not uid and state is not None:
            user_obj = getattr(state, "user", None)
            if isinstance(user_obj, dict):
                uid = user_obj.get("user_id")
            elif user_obj is not None:
                uid = getattr(user_obj, "user_id", None)
        if not uid and state is not None:
            session_obj = getattr(state, "session", None)
            if isinstance(session_obj, dict):
                uid = session_obj.get("user_id")
            elif session_obj is not None:
                uid = getattr(session_obj, "user_id", None)
        if not isinstance(uid, str) or not uid.strip():
            raise HTTPException(status_code=401, detail="Authenticated session required")
        return uid.strip()

    resolved_auth = auth_dependency if auth_dependency is not None else _default_session_user

    def _require_session_user(session_user_id: Any) -> str:
        if not isinstance(session_user_id, str) or not session_user_id.strip():
            raise HTTPException(status_code=401, detail="Authenticated session required")
        return session_user_id.strip()

    def _reject_spoofed_user_id(body: dict[str, Any], session_user_id: str) -> None:
        if isinstance(body, dict) and "user_id" in body and body["user_id"] is not None:
            supplied = str(body["user_id"]).strip()
            if supplied and supplied != session_user_id:
                raise HTTPException(
                    status_code=403,
                    detail="Caller-supplied user_id does not match authenticated session",
                )

    def _raise_http(exc: Exception) -> None:
        if isinstance(exc, KeyError):
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if isinstance(exc, PermissionError):
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if isinstance(exc, TimeoutError):
            raise HTTPException(status_code=410, detail=str(exc)) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raise exc

    @api.get("/approvals")
    def get_approvals(
        include_card_meta: bool = False,
        session_user_id: str = Depends(resolved_auth),
    ) -> Any:
        uid = _require_session_user(session_user_id)
        return target_ledger.list_pending_approvals(uid, include_card_meta=include_card_meta)

    @api.post("/approvals/{action_id}/decide")
    def post_decide(
        action_id: str,
        body: dict[str, Any],
        session_user_id: str = Depends(resolved_auth),
    ) -> dict[str, Any]:
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        try:
            return target_ledger.decide(
                action_id,
                str(body.get("choice", "")),
                plan_hash=str(body.get("plan_hash", "")),
                user_id=uid,
                edits=body.get("edits"),
            )
        except Exception as exc:
            _raise_http(exc)
            raise

    @api.post("/approvals/{action_id}/undo")
    def post_undo(
        action_id: str,
        session_user_id: str = Depends(resolved_auth),
    ) -> dict[str, Any]:
        uid = _require_session_user(session_user_id)
        try:
            return target_ledger.undo(action_id, user_id=uid)
        except Exception as exc:
            _raise_http(exc)
            raise

    @api.get("/grants")
    def get_grants(session_user_id: str = Depends(resolved_auth)) -> list[dict[str, Any]]:
        uid = _require_session_user(session_user_id)
        return target_ledger.list_grants(uid)

    @api.post("/grants")
    def post_grant(
        body: dict[str, Any],
        session_user_id: str = Depends(resolved_auth),
    ) -> dict[str, Any]:
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        try:
            return target_ledger.create_grant(
                uid,
                str(body.get("action_type", "")),
                dict(body.get("scope") or {}),
                limits=body.get("limits"),
                expires_at=body.get("expires_at"),
                tier=str(body.get("tier", "A")),
                created_via="web_app",
            )
        except Exception as exc:
            _raise_http(exc)
            raise

    @api.post("/grants/{grant_id}/revoke")
    def post_revoke_grant(
        grant_id: str,
        session_user_id: str = Depends(resolved_auth),
    ) -> dict[str, Any]:
        uid = _require_session_user(session_user_id)
        try:
            return target_ledger.revoke_grant(grant_id, user_id=uid)
        except Exception as exc:
            _raise_http(exc)
            raise

    @api.post("/autonomy/pause")
    def post_pause_autonomy(
        body: dict[str, Any],
        session_user_id: str = Depends(resolved_auth),
    ) -> dict[str, Any]:
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        try:
            return target_ledger.pause_autonomy(
                uid,
                bool(body.get("paused", True)),
                via="web_app",
            )
        except Exception as exc:
            _raise_http(exc)
            raise

    @api.get("/deadlines")
    def get_deadlines(
        horizon_days: int = 90,
        session_user_id: str = Depends(resolved_auth),
    ) -> dict[str, Any]:
        uid = _require_session_user(session_user_id)
        try:
            return deadlines_for(uid, horizon_days=horizon_days)
        except Exception as exc:
            _raise_http(exc)
            raise

    @api.post("/playbooks/{playbook_id}/run")
    def post_run_playbook(
        playbook_id: str,
        body: dict[str, Any],
        session_user_id: str = Depends(resolved_auth),
    ) -> dict[str, Any]:
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        trigger = body.get("trigger") if isinstance(body.get("trigger"), dict) else body
        try:
            return run_playbook(
                playbook_id,
                trigger,
                user_id=uid,
                goal_id=body.get("goal_id"),
                now=body.get("now"),
                dry_run=bool(body.get("dry_run", False)),
            )
        except Exception as exc:
            _raise_http(exc)
            raise

    @api.post("/packets/render")
    def post_render_packet(
        body: dict[str, Any],
        session_user_id: str = Depends(resolved_auth),
    ) -> dict[str, Any]:
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        facts_in = body.get("facts")
        if not isinstance(facts_in, list):
            raise HTTPException(status_code=400, detail="facts must be a list")
        try:
            return render_packet(
                str(body.get("kind", "")),
                facts_in,
                user_id=uid,
                lang=str(body.get("lang", "en")),
                goal_id=body.get("goal_id"),
                ledger=target_ledger,
            )
        except Exception as exc:
            _raise_http(exc)
            raise

    return api


# Optional FastAPI router and MCP App cards (plan/SHARED.md §5.2)
router = build_router()
cards: dict[str, dict[str, Any]] = {
    "approval": {
        "html": "cards/approval.html",
        "tool": "list_pending_approvals",
        "fallback": approval_text_fallback,
    },
    "hearing": {
        "html": "cards/hearing.html",
        "tool": "deadlines_for",
        "fallback": hearing_text_fallback,
    },
}

__all__ = [
    "router",
    "build_router",
    "handlers",
    "jobs",
    "cards",
    "verify_summons",
    "run_playbook",
    "deadlines_for",
    "render_packet",
    "approved_packet_pdf",
    "withdraw_watch_consent",
    "dispatch_due_deadline_events",
    "configure_watch_provider",
    "on_goal_match",
    "on_report_verified",
    "on_report_contradicted",
    "propose_action",
    "list_pending_approvals",
    "decide",
    "card_decide",
    "create_grant",
    "list_grants",
    "revoke_grant",
    "pause_autonomy",
    "undo",
]
