"""Module entry point loaded by the shared FastAPI host (plan/SHARED.md §5.2).

Keep top-level imports to the Python standard library and foundation/ only so
CI can import this file with no installed packages and no API keys.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
from typing import Any
import uuid

try:
    from . import playbooks as _playbooks
    from .cards_render import (
        approval_text_fallback,
        hearing_text_fallback,
        mask_summons_number,
        redact_third_party_names,
    )
    from .ledger import DEFAULT_LEDGER, SQLiteLedger
    from .packets import approved_packet_pdf, render_packet
    from .playbooks import (
        MAX_SNAPSHOT_AGE,
        _confirms_default,
        _confirms_upcoming,
        _ny_day,
        _oath_code,
        deadlines_for as _playbooks_deadlines_for,
        dispatch_deadline_event,
        hearing_plan,
        hearing_start_utc,
        reserve_deadline_events,
        reserve_missed_hearing_notifications,
        run_playbook,
        hearing_time_has_passed,
        watch_consent_is_withdrawn,
        withdraw_watch_consent,
    )
    from .verify_summons import CHECK_ID, MASKABLE_TICKET_PATTERN, _lookup_ticket, _parse_instant, verify_summons
except ImportError:
    import playbooks as _playbooks
    from cards_render import (
        approval_text_fallback,
        hearing_text_fallback,
        mask_summons_number,
        redact_third_party_names,
    )
    from ledger import DEFAULT_LEDGER, SQLiteLedger
    from packets import approved_packet_pdf, render_packet
    from playbooks import (
        MAX_SNAPSHOT_AGE,
        _confirms_default,
        _confirms_upcoming,
        _ny_day,
        _oath_code,
        deadlines_for as _playbooks_deadlines_for,
        dispatch_deadline_event,
        hearing_plan,
        hearing_start_utc,
        reserve_deadline_events,
        reserve_missed_hearing_notifications,
        run_playbook,
        hearing_time_has_passed,
        watch_consent_is_withdrawn,
        withdraw_watch_consent,
    )
    from verify_summons import CHECK_ID, MASKABLE_TICKET_PATTERN, _lookup_ticket, _parse_instant, verify_summons


_OATH_DATASET_ID = "jz4z-kudi"
_OATH_SOURCE_ID = "oath-hearings"
_WATCH_PROVIDER: Callable[[], Iterable[dict[str, Any]]] | None = None
_DEADLINE_EVENT_LEDGER: SQLiteLedger | None = None
_LOG = logging.getLogger(__name__)


def _resolve_now_utc(now: str | datetime | date | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now datetime must be timezone-aware")
        return now.astimezone(timezone.utc)
    if isinstance(now, date):
        return datetime(now.year, now.month, now.day, 12, 0, tzinfo=timezone.utc)
    if isinstance(now, str) and now.strip():
        text = now.strip()
        if len(text) == 10:
            return _resolve_now_utc(date.fromisoformat(text))
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("now timestamp must include a timezone")
        return parsed.astimezone(timezone.utc)
    raise ValueError("now must be an ISO timestamp, datetime, date, or None")


def configure_watch_provider(
    provider: Callable[[], Iterable[dict[str, Any]]] | None,
    *,
    event_ledger: SQLiteLedger | None = None,
) -> None:
    """Register trusted watches and a file-backed outbox for scheduled delivery."""
    if event_ledger is not None:
        _validate_event_ledger(event_ledger, error_type=ValueError)
    global _WATCH_PROVIDER, _DEADLINE_EVENT_LEDGER
    _WATCH_PROVIDER = provider
    _DEADLINE_EVENT_LEDGER = event_ledger


def _validate_event_ledger(event_ledger: Any, *, error_type: type[Exception]) -> None:
    ledger_path = getattr(event_ledger, "db_path", None)
    if not isinstance(ledger_path, (str, Path)) or str(ledger_path) in {"", ":memory:"}:
        raise error_type("Scheduled deadline delivery requires a file-backed ledger.")
    if Path(ledger_path).resolve() == _playbooks._deadlines_db_path().resolve():
        raise error_type("Deadline delivery ledger must use a separate database file.")


def deadlines_for(
    user_id: str,
    *,
    keys: list[str] | None = None,
    horizon_days: int = 90,
    now: str | datetime | date | None = None,
    watches: Any = None,
) -> dict[str, Any]:
    """Query deadlines using the configured trusted watch provider by default."""
    resolved_watches = _current_watches() if watches is None else watches
    return _playbooks_deadlines_for(
        user_id, keys=keys, horizon_days=horizon_days, now=now, watches=resolved_watches
    )


def _current_watches() -> tuple[dict[str, Any], ...]:
    return tuple(_WATCH_PROVIDER() or ()) if _WATCH_PROVIDER is not None else ()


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

def _extract_summons_from_goal_match(change: dict[str, Any], fields: dict[str, Any]) -> str | None:
    for key in ("summons_number", "ticket_number"):
        ticket = _lookup_ticket(fields.get(key))
        if MASKABLE_TICKET_PATTERN.fullmatch(ticket):
            return ticket
    place_keys = change.get("place_keys")
    if isinstance(place_keys, list):
        for item in place_keys:
            if isinstance(item, dict) and item.get("type") in ("summons", "summons_number"):
                ticket = _lookup_ticket(item.get("value"))
                if MASKABLE_TICKET_PATTERN.fullmatch(ticket):
                    return ticket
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
    if dataset_id != _OATH_DATASET_ID and (dataset_id or source_id != _OATH_SOURCE_ID):
        return None

    owner = subscription.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        return None
    user_id = owner.strip()

    try:
        now_dt = _resolve_now_utc(now)
    except (ValueError, OverflowError):
        return None

    observed_at = _parse_instant(change.get("observed_at"))
    change_id = change.get("change_id")
    if not isinstance(change_id, str) or not change_id.strip() or observed_at is None:
        return None
    change_id = change_id.strip()
    if observed_at > now_dt or now_dt - observed_at > MAX_SNAPSHOT_AGE:
        return None
    for timestamp_field in ("source_updated_at", "as_of", "data_as_of", "fetched_at"):
        if change.get(timestamp_field) is None:
            continue
        official_at = _parse_instant(change[timestamp_field])
        if official_at is None or official_at > now_dt or now_dt - official_at > MAX_SNAPSHOT_AGE:
            return None
    if subscription.get("active", True) is not True or any(
        subscription.get(field) is not None for field in ("revoked_at", "withdrawn_at")
    ):
        return None
    raw_expires = subscription.get("expires_at")
    if raw_expires is not None:
        expires_dt = _parse_instant(raw_expires)
        if expires_dt is None or expires_dt <= now_dt:
            return None
    key_type = str(subscription.get("key_type") or "").strip().lower()
    # OATH rows are sensitive regardless of how a matcher labels the key.
    consent_dt = _parse_instant(subscription.get("consent_at"))
    if consent_dt is None or consent_dt > observed_at:
        return None
    if key_type == "bbl":
        bbl = str(subscription.get("key_value") or "").strip()
        try:
            if watch_consent_is_withdrawn(user_id, bbl, consent_dt):
                return None
        except Exception:
            _LOG.exception("Could not check persisted OATH watch withdrawal; suppressing goal match")
            return None

    fields = change.get("fields") if isinstance(change.get("fields"), dict) else {}
    raw_summons = _extract_summons_from_goal_match(change, fields)
    masked_summons = mask_summons_number(raw_summons)
    change_kind = str(change.get("change") or "").strip().lower()
    if change_kind not in {"new", "changed", "removed"}:
        return None
    if any(record.get("ambiguous", False) is not False or record.get("confirmed", True) is not True
           for record in (change, fields)):
        return None
    status = _oath_code(fields.get("hearing_status") or fields.get("status"))
    result = _oath_code(fields.get("hearing_result"))
    match_id = uuid.uuid5(uuid.NAMESPACE_URL, repr((user_id, change_id))).hex
    dedupe_key = f"goal_match:{match_id}"
    target_ledger = ledger_instance if ledger_instance is not None else DEFAULT_LEDGER

    if change_kind == "removed" or _confirms_default(status, result):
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
            "card_id": f"crd_{match_id}",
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
                        "status": "DEFAULTED" if change_kind != "removed" else "UNKNOWN",
                        "summons_masked": masked_summons,
                    },
                    "known_at": observed_at.isoformat(),
                }
            ],
            "action_ids": [],
            "priority": 1,
            "created_at": now_dt.isoformat().replace("+00:00", "Z"),
            "dedupe_key": dedupe_key,
        }
        return target_ledger.emit_event("card.ready", card, now=now_dt, event_id=dedupe_key)

    if not _confirms_upcoming(status, result):
        return None
    changed_fields = change.get("changed_fields")
    if change_kind == "changed" and changed_fields is not None:
        if not isinstance(changed_fields, list) or not any(
            field in {"hearing_date", "hearing_status", "hearing_result", "status"}
            for field in changed_fields if isinstance(field, str)
        ):
            return None

    ny_today = _ny_day(now_dt)
    if ny_today is None:
        return None
    plan = hearing_plan(fields.get("hearing_date"), today=ny_today)
    if (
        plan["hearing_on"] == "UNKNOWN"
        or date.fromisoformat(plan["hearing_on"]) < ny_today
        or (date.fromisoformat(plan["hearing_on"]) == ny_today
            and hearing_time_has_passed(fields.get("hearing_date"), now_dt))
    ):
        return None

    hearing_iso = plan["hearing_on"]
    prep_by = plan["prep_by"]
    action_payload = {
        "kind": "hearing_reminder",
        "hearing_on": hearing_iso,
        "due_on": hearing_iso,
        "prep_by": prep_by,
        "summons_masked": masked_summons,
        "change_id": change_id,
        "sub_id": subscription.get("sub_id"),
    }
    identity = (
        user_id,
        subscription.get("sub_id") or (key_type, subscription.get("key_value")),
        raw_summons or change.get("row_key") or change_id,
        hearing_iso,
    )
    dedupe_key = f"hearing_reminder:{uuid.uuid5(uuid.NAMESPACE_URL, repr(identity)).hex}"

    subject = f" for summons {masked_summons}" if raw_summons else ""
    preview = (
        f"Add OATH hearing reminder{subject} on {hearing_iso} "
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
        scope={"kind": "calendar", "id": "hearings"},
        now=now_dt,
        dedupe_key=dedupe_key,
    )


_REPORT_RESOLVER: Callable[[str, str], dict[str, Any] | None] | None = None


def configure_report_resolver(resolver: Callable[[str, str], dict[str, Any] | None] | None) -> None:
    """Register the host's trusted resolver for saved report and verification evidence."""
    global _REPORT_RESOLVER
    _REPORT_RESOLVER = resolver


def _resolve_report_evidence(
    payload: dict[str, Any], resolver: Any, now: datetime, *,
    result: str, official_status: str, allow_synthetic_replay: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    if not isinstance(payload, dict) or payload.get("kind") != "summons":
        return None
    report_id, verification_id = payload.get("report_id"), payload.get("verification_id")
    if not isinstance(report_id, str) or not report_id.strip() or not isinstance(verification_id, str) or not verification_id.strip():
        return None
    lookup = resolver if resolver is not None else _REPORT_RESOLVER
    if not callable(lookup):
        return None
    try:
        record = lookup(report_id, verification_id)
    except Exception:
        return None
    if not isinstance(record, dict):
        return None
    report, verification = record.get("report"), record.get("verification")
    if not isinstance(report, dict) or not isinstance(verification, dict):
        return None
    if (report.get("report_id") != report_id or report.get("kind") != "summons"
        or verification.get("verification_id") != verification_id or verification.get("report_id") != report_id):
        return None
    user_id = report.get("user_id")
    if not isinstance(user_id, str) or not user_id.strip():
        return None
    signals = {"check_id": CHECK_ID, "official_status": official_status, "result": result}
    if report.get("state") != result or any(verification.get(key) != value for key, value in signals.items()):
        return None
    signals.update(state=result, subject_key=report.get("subject_key"))
    if any(key in payload and payload[key] != value for key, value in signals.items()):
        return None

    hearing = record.get("hearing")
    if not isinstance(hearing, dict) or hearing.get("dataset_id") != _OATH_DATASET_ID:
        return None
    origin = hearing.get("origin")
    if origin != "official_nyc_open_data" and not (
        allow_synthetic_replay and origin == "synthetic" and report.get("replayed") is True
    ):
        return None
    row, as_of = hearing.get("row"), _parse_instant(hearing.get("as_of"))
    ran_at = _parse_instant(verification.get("ran_at"))
    if not isinstance(row, dict) or as_of is None or ran_at is None or not as_of <= ran_at <= now:
        return None
    if now - as_of > MAX_SNAPSHOT_AGE:
        return None

    # Recheck the exact summons, BBL when applicable, and date against the cited row.
    recomputed = verify_summons(report, {
        "oath_rows": [row], "as_of": hearing["as_of"], "now": verification["ran_at"],
        "identifier_scheme": hearing.get("identifier_scheme"),
    })
    if recomputed["report_id"] != report_id or recomputed["result"] != result:
        return None
    citation = recomputed["sources"][0]
    sources = verification.get("sources")
    if not isinstance(sources, list):
        return None
    oath_sources = [source for source in sources if isinstance(source, dict) and source.get("dataset_id") == _OATH_DATASET_ID]
    if len(oath_sources) != 1:
        return None
    source = oath_sources[0]
    if source.get("row_ref") != citation["row_ref"] or _parse_instant(source.get("as_of")) != as_of:
        return None
    # Construct the projection from the verifier's fixed label, masked reference,
    # and validated timestamp. No other source or row fields go to the ledger.
    if origin == "synthetic":
        citation = {**citation, "replayed": True}
    return report, verification, row, citation


def _report_summons_label(row: dict[str, Any]) -> str:
    ticket = _lookup_ticket(row.get("ticket_number"))
    return mask_summons_number(ticket) if MASKABLE_TICKET_PATTERN.fullmatch(ticket) else "on file"


def on_report_verified(
    payload: dict[str, Any], *, ledger_instance: Any = None,
    now: str | datetime | date | None = None, report_resolver: Any = None,
    allow_synthetic_replay: bool = False,
) -> dict[str, Any] | None:
    """Create a reminder only from a trusted, verified, eligible summons report."""
    try:
        now_dt = _resolve_now_utc(now)
    except (ValueError, OverflowError):
        return None
    resolved = _resolve_report_evidence(
        payload, report_resolver, now_dt, result="verified", official_status="agrees",
        allow_synthetic_replay=allow_synthetic_replay,
    )
    if resolved is None:
        return None
    report, verification, row, citation = resolved
    if not _confirms_upcoming(_oath_code(row.get("hearing_status")), _oath_code(row.get("hearing_result"))):
        return None
    ny_today = _ny_day(now_dt)
    if ny_today is None:
        return None
    raw_hearing_date = row["hearing_date"]
    plan = hearing_plan(raw_hearing_date, today=ny_today)
    if plan["hearing_on"] == "UNKNOWN" or date.fromisoformat(plan["hearing_on"]) < ny_today:
        return None
    hearing_iso = plan["hearing_on"]
    hearing_local = datetime.fromisoformat(raw_hearing_date)
    # OATH uses both date strings and floating midnight placeholders for date-only rows.
    all_day = hearing_local.time() == datetime.min.time()
    masked_summons = _report_summons_label(row)
    action_payload = {
        "kind": "hearing_reminder", "hearing_on": hearing_iso, "due_on": hearing_iso,
        "prep_by": plan["prep_by"], "summons_masked": masked_summons,
        "report_id": report["report_id"], "verification_id": verification["verification_id"],
        "evidence": [citation], "all_day": all_day,
    }
    if not all_day:
        hearing_start = hearing_start_utc(hearing_local)
        if hearing_start is None or hearing_start <= now_dt:
            return None
        action_payload["event_start"] = hearing_start.isoformat().replace("+00:00", "Z")
    outside_ai = (
        report.get("proposed_by") == "outside_ai" or report.get("origin") == "outside_ai"
        or report.get("channel") == "mcp"
    )
    preview = f"Add OATH hearing reminder for summons {masked_summons} on {hearing_iso} (unofficial summary of public records)"
    target_ledger = ledger_instance if ledger_instance is not None else DEFAULT_LEDGER
    hearing_key = action_payload.get("event_start", hearing_iso)
    return target_ledger.propose_action(
        report["user_id"].strip(), type="calendar.create_event", tier="A", payload=action_payload,
        preview=preview, scope={"kind": "calendar", "id": "hearings"}, now=now_dt,
        proposed_by="outside_ai" if outside_ai else "module",
        dedupe_key=f"report_verified:{report['report_id']}:{hearing_key}",
    )


def on_report_contradicted(
    payload: dict[str, Any],
    *,
    ledger_instance: Any = None,
    now: str | datetime | date | None = None,
    report_resolver: Any = None,
) -> dict[str, Any] | None:
    """Surface a disagreement card when OATH disagrees with a report (never proposes/executes)."""
    try:
        ts = _resolve_now_utc(now)
    except (ValueError, OverflowError):
        return None
    resolved = _resolve_report_evidence(
        payload, report_resolver, ts, result="contradicted", official_status="disagrees",
    )
    if resolved is None:
        return None
    report, verification, row, citation = resolved
    user_id = report["user_id"].strip()
    report_id = report["report_id"]
    masked_summons = _report_summons_label(row)
    card_key = uuid.uuid5(uuid.NAMESPACE_URL, repr(("report_contradicted", user_id, report_id))).hex
    dedupe_key = f"report_contradicted:{card_key}"

    card: dict[str, Any] = {
        "card_id": f"crd_{card_key[:12]}",
        "user_id": user_id,
        "kind": "report",
        "title": f"OATH disagreed on summons {masked_summons} (unofficial summary of public records)",
        "why_mine": (
            "OATH Hearings Division record disagreed with the submitted report "
            "(unofficial summary of public records)."
        ),
        "facts": [citation],
        "action_ids": [],
        "priority": 1,
        "created_at": ts.isoformat().replace("+00:00", "Z"),
        "dedupe_key": dedupe_key,
        "report_id": report_id,
        "verification_id": verification["verification_id"],
    }

    target_ledger = ledger_instance if ledger_instance is not None else DEFAULT_LEDGER
    return target_ledger.emit_event("card.ready", card, now=ts, event_id=dedupe_key)


handlers = {
    "goal.match": on_goal_match,
    "report.verified": on_report_verified,
    "report.contradicted": on_report_contradicted,
}

# ---- Scheduled jobs ----

def _deadline_delivery(event: dict[str, Any], now: datetime) -> tuple[str, dict[str, Any]]:
    payload = event["payload"]
    if event.get("topic") == "deadline.due":
        return "deadline.due", redact_third_party_names(payload)

    if event.get("kind") == "default_notice_missing":
        title = "OATH default recorded. Check your official notice."
        why_mine = payload["message"]
        fact = {"kind": "oath_default", "source": payload["source"], "value": payload["hearing_on"]}
    elif event.get("kind") == "missed_hearing_notification":
        title = "OATH missed-hearing notice"
        why_mine = (
            f"If you are the respondent, the calculated first-request date is {payload['due_on']}. "
            "Check your official default decision and contact OATH about reopening."
        )
        fact = {**payload["source_fact"], "place": {}}
    else:
        raise ValueError("Unknown deadline event kind.")
    event_id = event["event_id"]
    return "card.ready", {
        "card_id": f"crd_{event_id}",
        "user_id": payload["user_id"],
        "kind": "alert",
        "title": f"{title} (unofficial summary of public records)",
        "why_mine": why_mine,
        "facts": [redact_third_party_names(fact)],
        "action_ids": [],
        "priority": 1,
        "created_at": now.isoformat(),
        "dedupe_key": event_id,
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
    # Materialize once for reservation; generators are single-use. Refresh the
    # provider before each acceptance so a revocation takes effect immediately.
    provider = _WATCH_PROVIDER if watches is None else None
    initial = provider() if provider is not None else watches
    resolved_watches = tuple(initial or ())
    if not resolved_watches:
        return {"reserved": 0, "dispatched": 0, "failed": 0, "skipped": True}

    now_dt = _resolve_now_utc(now)
    now_iso = now_dt.isoformat().replace("+00:00", "Z")
    target_ledger = ledger_instance if ledger_instance is not None else _DEADLINE_EVENT_LEDGER
    if target_ledger is None:
        raise RuntimeError("Configure a durable event ledger before dispatching deadline events.")
    _validate_event_ledger(target_ledger, error_type=RuntimeError)

    due_events = reserve_deadline_events(resolved_watches, now=now_iso, horizon_days=horizon_days, limit=limit)
    missed_events = reserve_missed_hearing_notifications(resolved_watches, now=now_iso, limit=limit)
    all_events = [*due_events, *missed_events]

    dispatched = 0
    failed = 0

    queued_event = None

    def _accept(event: dict[str, Any]) -> bool:
        nonlocal queued_event
        topic, payload = _deadline_delivery(event, now_dt)
        queued_event = target_ledger.emit_event(
            topic, payload, now=now_dt, event_id=event["event_id"], notify=False
        )
        return True

    for event in all_events:
        queued_event = None
        try:
            current_watches = resolved_watches
            if provider is not None:
                refreshed = _WATCH_PROVIDER() if _WATCH_PROVIDER is not None else ()
                # The same one-shot iterator represents this batch's original
                # snapshot. A replacement (even empty) supplies new consent.
                if refreshed is not initial or not isinstance(initial, Iterator):
                    current_watches = tuple(refreshed or ())
            accepted = dispatch_deadline_event(event, current_watches, now=now_iso, accept=_accept)
        except Exception:
            _LOG.exception("Failed to dispatch a deadline event")
            failed += 1
            continue
        if not accepted:
            failed += 1
            continue
        dispatched += 1
        if queued_event is not None:
            try:
                target_ledger.notify_event(queued_event)
            except Exception:
                _LOG.exception("Listener failed for a persisted deadline event")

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
    resolve_hearing_evidence: Callable | None = None,
    resolve_heat_evidence: Callable | None = None,
) -> Any:
    """Build the FastAPI APIRouter lazily using authenticated session identities."""
    try:
        from fastapi import APIRouter, Depends, HTTPException, Request
    except ImportError:
        return None

    target_ledger = ledger_instance if ledger_instance is not None else DEFAULT_LEDGER
    api = APIRouter()

    def _default_session_user(request) -> str:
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

    # FastAPI must see the Request class even though it is imported lazily.
    _default_session_user.__annotations__["request"] = Request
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

    def _body_object(value: Any, label: str = "body") -> dict[str, Any]:
        if not isinstance(value, dict):
            raise HTTPException(status_code=400, detail=f"{label} must be an object")
        return value

    def _optional_string(body: dict[str, Any], key: str) -> None:
        if key in body and body[key] is not None and not isinstance(body[key], str):
            raise HTTPException(status_code=400, detail=f"{key} must be a string")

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
        body = _body_object(body)
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        if "choice" in body and not isinstance(body["choice"], str):
            raise HTTPException(status_code=400, detail="choice must be a string")
        if "plan_hash" in body and not isinstance(body["plan_hash"], str):
            raise HTTPException(status_code=400, detail="plan_hash must be a string")
        if body.get("edits") is not None and not isinstance(body["edits"], dict):
            raise HTTPException(status_code=400, detail="edits must be an object")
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
        body = _body_object(body)
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        for key in ("action_type", "tier"):
            if key in body and not isinstance(body[key], str):
                raise HTTPException(status_code=400, detail=f"{key} must be a string")
        if not isinstance(body.get("scope", {}), dict):
            raise HTTPException(status_code=400, detail="scope must be an object")
        if body.get("limits") is not None and not isinstance(body["limits"], dict):
            raise HTTPException(status_code=400, detail="limits must be an object")
        if body.get("limits") is not None and "max_per_day" in body["limits"]:
            cap = body["limits"]["max_per_day"]
            if type(cap) is not int or cap < 1:
                raise HTTPException(status_code=400, detail="limits.max_per_day must be a positive integer")
        if body.get("expires_at") is not None and not isinstance(body["expires_at"], str):
            raise HTTPException(status_code=400, detail="expires_at must be a string")
        if body.get("expires_at") is not None:
            try:
                expiration_text = body["expires_at"].strip()
                if expiration_text.endswith("Z"):
                    expiration_text = expiration_text[:-1] + "+00:00"
                expiration = datetime.fromisoformat(expiration_text)
                if expiration.tzinfo is None or expiration.utcoffset() is None:
                    raise ValueError("timezone required")
            except (ValueError, OverflowError):
                raise HTTPException(status_code=400, detail="expires_at must be a timezone-aware ISO timestamp")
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
        body = _body_object(body)
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        if "paused" in body and not isinstance(body["paused"], bool):
            raise HTTPException(status_code=400, detail="paused must be a boolean")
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
        user_id: str | None = None,
    ) -> dict[str, Any]:
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id({"user_id": user_id}, uid)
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
        body = _body_object(body)
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        if "trigger" in body and not isinstance(body["trigger"], dict):
            raise HTTPException(status_code=400, detail="trigger must be an object")
        if "dry_run" in body and not isinstance(body["dry_run"], bool):
            raise HTTPException(status_code=400, detail="dry_run must be a boolean")
        _optional_string(body, "goal_id")
        _optional_string(body, "now")
        trigger = body.get("trigger", body)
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
        body = _body_object(body)
        uid = _require_session_user(session_user_id)
        _reject_spoofed_user_id(body, uid)
        facts_in = body.get("facts")
        if not isinstance(facts_in, list):
            raise HTTPException(status_code=400, detail="facts must be a list")
        if not all(isinstance(item, dict) for item in facts_in):
            raise HTTPException(status_code=400, detail="facts must contain objects")
        for key in ("kind", "lang"):
            if key in body and not isinstance(body[key], str):
                raise HTTPException(status_code=400, detail=f"{key} must be a string")
        _optional_string(body, "goal_id")
        try:
            return render_packet(
                str(body.get("kind", "")),
                facts_in,
                user_id=uid,
                lang=str(body.get("lang", "en")),
                goal_id=body.get("goal_id"),
                ledger=target_ledger,
                resolve_hearing_evidence=resolve_hearing_evidence,
                resolve_heat_evidence=resolve_heat_evidence,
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
    "configure_report_resolver",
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
