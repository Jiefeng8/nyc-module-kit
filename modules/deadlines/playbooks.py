"""Offline Never Default and missed-hearing playbooks."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
import sys
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from foundation import facts  # noqa: E402

try:
    from .verify_summons import (MAX_OATH_SNAPSHOT_ROWS, MAX_SNAPSHOT_AGE, OPERATIONAL_TICKET_SCHEME,
                                 PRIVATE_OPERATIONAL, PROTECTED_TICKET_PATTERN, _parse_instant, _ticket_number,
                                 derive_bbl, parse_sane_date, verify_summons)
except ImportError:
    from verify_summons import (MAX_OATH_SNAPSHOT_ROWS, MAX_SNAPSHOT_AGE, OPERATIONAL_TICKET_SCHEME,
                                PRIVATE_OPERATIONAL, PROTECTED_TICKET_PATTERN, _parse_instant, _ticket_number,
                                derive_bbl, parse_sane_date, verify_summons)

DATASET = "jz4z-kudi"
NEVER_DEFAULT = "oath-never-default"
MISSED_HEARING = "oath-missed-hearing"
UPCOMING_STATUSES = {"NEW ISSUANCE", "RESCHEDULED"}
DEFAULT_RESULTS = {"DEFAULT", "DEFAULTED", "DEFAULT/NO APPEARNCE", "DEFAULT/ NO APPEARANCE"}
NO_RESULT = {"", "NONE"}
EVENT_LEASE_DURATION = timedelta(minutes=5)
DEADLINES_SCHEMA_VERSION = 1
PREP_DAYS = 7
SQLITE_BUSY_TIMEOUT_SECONDS = 15
OATH_HEARINGS = "https://www.nyc.gov/site/oath/hearings/hearings-frequently-asked-questions.page"
OATH_RESCHEDULE = "https://www.nyc.gov/site/oath/hearings/reschedule-upcoming-hearing.page"
OATH_REOPEN = "https://www.nyc.gov/site/oath/hearings/reopen-a-missed-hearing-default-online.page"
OATH_MISSED_HEARING_CITE = {
    "rule": "Planning estimate from the missed hearing date. The filing period uses the default decision's mailing or hand-delivery date.",
    "url": "https://www.nyc.gov/site/oath/hearings/missed-hearings-default-frequently-asked-questions.page",
    "checked_on": "2026-12-07",
}
FIRST_REQUEST_CITE = {
    "rule": "48 RCNY section 6-21(b) measures the first-request window from mailing or hand delivery of the default decision.",
    "url": "https://www.nyc.gov/site/oath/hearings/subchapter-e-defaults.page",
    "checked_on": "2026-12-07",
}
LATE_REQUEST_CITE = {
    "rule": "Under 48 RCNY section 6-21(c), a late request generally must be filed within one year from the default decision date, "
            "with a reasonable excuse and supporting documents. The Hearing Officer decides whether to grant it.",
    "url": FIRST_REQUEST_CITE["url"],
    "checked_on": "2026-12-07",
}
MISSING_NOTICE_REASON = "The default notice mailing or hand-delivery date is UNKNOWN."
DEFAULT_NOTICE_ALERT = "default_notice_missing"
COMPUTATION_CITE = {
    "rule": "48 RCNY section 6-04(a) excludes the start day and extends weekends and legal holidays.",
    "url": "https://www.nyc.gov/site/oath/hearings/subchapter-a-general-matters.page",
    "checked_on": "2026-12-07",
}
PREP_CITE = {
    "rule": "Never Default recommends preparing seven calendar days before the OATH hearing.",
    "url": OATH_HEARINGS,
    "checked_on": "2026-12-07",
}

try:
    NEW_YORK = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:
    NEW_YORK = None


def _ny_day(clock: datetime) -> date | None:
    if clock.utcoffset() is None:
        return None
    if NEW_YORK is not None:
        try:
            return clock.astimezone(NEW_YORK).date()
        except OverflowError:
            return None
    try:
        clock = clock.astimezone(timezone.utc)
    except OverflowError:
        return None
    if clock.year < 2007:
        return None
    # Minimal fallback for hosts without IANA data. Under 15 USC 260a, NYC
    # changes at 07:00 UTC on the second March Sunday and 06:00 UTC on the
    # first November Sunday. These rules took effect in 2007.
    march = datetime(clock.year, 3, 8, 7, tzinfo=timezone.utc)
    november = datetime(clock.year, 11, 1, 6, tzinfo=timezone.utc)
    spring = march + timedelta(days=(6 - march.weekday()) % 7)
    autumn = november + timedelta(days=(6 - november.weekday()) % 7)
    return (clock - timedelta(hours=4 if spring <= clock < autumn else 5)).date()


def _first_request_due(notice_on: date, calendar: Any) -> date | None:
    """Require a trusted complete legal-holiday calendar for the days consulted."""
    if not isinstance(calendar, Mapping) or not isinstance(calendar.get("holidays"), (list, tuple)):
        return None
    try:
        start = date.fromisoformat(calendar["valid_from"])
        end = date.fromisoformat(calendar["valid_through"])
        holidays = {date.fromisoformat(day) for day in calendar["holidays"]}
    except (KeyError, TypeError, ValueError):
        return None
    # Section 6-21(b) already measures from mailing or hand delivery.
    # Section 6-04(a) extends the last day only.
    if (date.max - notice_on).days < 75:
        return None
    due = notice_on + timedelta(days=75)
    while start <= due <= end:
        if due.weekday() < 5 and due not in holidays:
            return due
        if due == date.max:
            break
        due += timedelta(days=1)
    return None

def _open_deadlines() -> sqlite3.Connection:
    path = Path(os.environ.get("NYC_DEADLINES_DB") or Path.home() / ".nyc-module-kit" / "deadlines.sqlite3")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
    try:
        connection.execute("PRAGMA secure_delete = ON")
        _initialize_deadlines(connection)
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def _initialize_deadlines(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version == DEADLINES_SCHEMA_VERSION:
        return
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        # Another process may have initialized the store while we waited.
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == DEADLINES_SCHEMA_VERSION:
            return
        if version != 0:
            raise sqlite3.DatabaseError("Unsupported deadlines database schema version.")
        for statement in _DEADLINES_SCHEMA_V1.split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(f"PRAGMA user_version = {DEADLINES_SCHEMA_VERSION}")


_DEADLINES_SCHEMA_V1 = """
            CREATE TABLE IF NOT EXISTS deadlines (
                user_id TEXT NOT NULL, key_hash TEXT NOT NULL, observed_at TEXT NOT NULL,
                due_on TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY (user_id, key_hash)
            );
            CREATE TABLE IF NOT EXISTS missed_notifications (
                user_id TEXT NOT NULL, key_hash TEXT NOT NULL,
                PRIMARY KEY (user_id, key_hash)
            );
            CREATE TABLE IF NOT EXISTS deadline_event_delivery (
                event_id TEXT PRIMARY KEY, available_at TEXT NOT NULL,
                lease_token TEXT, delivered INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS withheld_deadlines (
                user_id TEXT NOT NULL, key_hash TEXT NOT NULL, observed_at TEXT NOT NULL,
                PRIMARY KEY (user_id, key_hash)
            );
            CREATE TABLE IF NOT EXISTS watch_deadlines (
                user_id TEXT NOT NULL, key_hash TEXT NOT NULL, bbl TEXT NOT NULL,
                observed_at TEXT NOT NULL, due_on TEXT NOT NULL, payload TEXT NOT NULL, consent_at TEXT NOT NULL,
                PRIMARY KEY (user_id, key_hash, bbl)
            );
            CREATE TABLE IF NOT EXISTS withheld_watch_deadlines (
                user_id TEXT NOT NULL, key_hash TEXT NOT NULL, bbl TEXT NOT NULL, observed_at TEXT NOT NULL,
                consent_at TEXT NOT NULL,
                PRIMARY KEY (user_id, key_hash, bbl)
            );
            CREATE TABLE IF NOT EXISTS watch_withdrawals (
                user_id TEXT NOT NULL, bbl TEXT NOT NULL, withdrawn_at TEXT NOT NULL,
                PRIMARY KEY (user_id, bbl)
            );
            CREATE TABLE IF NOT EXISTS watch_default_notice_alerts (
                user_id TEXT NOT NULL, key_hash TEXT NOT NULL, bbl TEXT NOT NULL,
                observed_at TEXT NOT NULL, consent_at TEXT NOT NULL, hearing_on TEXT,
                PRIMARY KEY (user_id, key_hash, bbl)
            );
            INSERT OR IGNORE INTO watch_deadlines
                SELECT user_id, key_hash, json_extract(payload, '$.source_fact.place.bbl'),
                       observed_at, due_on, payload, ''
                FROM deadlines WHERE json_extract(payload, '$.source_fact.place.bbl') IS NOT NULL;
            INSERT OR IGNORE INTO withheld_watch_deadlines
                SELECT w.user_id, w.key_hash, json_extract(d.payload, '$.source_fact.place.bbl'), w.observed_at, ''
                FROM withheld_deadlines AS w JOIN deadlines AS d USING (user_id, key_hash)
                WHERE json_extract(d.payload, '$.source_fact.place.bbl') IS NOT NULL;
            DELETE FROM withheld_deadlines WHERE (user_id, key_hash) IN (
                SELECT user_id, key_hash FROM deadlines
                WHERE json_extract(payload, '$.source_fact.place.bbl') IS NOT NULL
            );
            DELETE FROM deadlines WHERE json_extract(payload, '$.source_fact.place.bbl') IS NOT NULL;
        """


def hearing_plan(
    hearing_date_str: str | None, *, prep_days_before: int = PREP_DAYS, today: date | None = None
) -> dict[str, Any]:
    """Compute planning dates independently of hearing status or eligibility."""
    today = today or _ny_day(datetime.now(timezone.utc))
    hearing_on = parse_sane_date(hearing_date_str, today=today) if today is not None else None
    if hearing_on is None:
        return {
            "hearing_on": facts.UNKNOWN,
            "prep_by": facts.UNKNOWN,
            "missed_window_ends": facts.UNKNOWN,
            "cite": OATH_MISSED_HEARING_CITE,
        }
    return {
        "hearing_on": hearing_on.isoformat(),
        "prep_by": (hearing_on - timedelta(days=prep_days_before)).isoformat(),
        "missed_window_ends": (hearing_on + timedelta(days=75)).isoformat(),
        "cite": OATH_MISSED_HEARING_CITE,
    }


def _oath_code(value: Any) -> str | None:
    if value is None:
        return ""
    return value.strip().upper() if isinstance(value, str) else None


def _confirms_default(status: str | None, result: str | None) -> bool:
    return status == "DEFAULTED" and result in (NO_RESULT | DEFAULT_RESULTS)


def _confirms_upcoming(status: str | None, result: str | None) -> bool:
    if status == "RESCHEDULED" and result == "DEFAULTED":
        return True  # OATH can retain the previous default as the result after rescheduling.
    return status in UPCOMING_STATUSES and result in NO_RESULT


def _deadline_status(due_on: date, today: date) -> str:
    return "passed" if due_on < today else "due" if due_on == today else "upcoming"


def _store_deadline(
    connection: sqlite3.Connection, deadline: dict[str, Any], snapshot_at: datetime, *, bbl=None, consent_at=None, changes=None
) -> tuple[str | None, bool]:
    """Update one scoped deadline in the caller's transaction.

    New observations create or revise the run. An older publication cannot
    replace a newer row or clear a withholding fence. Same-publication hearing
    conflicts withhold the watched row; a later trusted notice revision can
    correct a missed-hearing deadline without changing the OATH publication.
    A restore clears the fence. Revisions retire undelivered leases and keep
    the delivered event IDs needed for deduplication.
    """
    key = (deadline["user_id"], deadline["key_hash"])
    table, withheld_table = _deadline_tables(bbl)
    scope = "user_id = ? AND key_hash = ?"
    row_key = key
    if bbl is not None:
        scope += " AND bbl = ?"
        row_key = (*key, bbl)
    observed_at = snapshot_at.isoformat(timespec="microseconds")
    withheld = connection.execute(
        f"SELECT observed_at FROM {withheld_table} WHERE {scope}", row_key
    ).fetchone()
    if withheld and (
        withheld[0] > observed_at
        or (withheld[0] == observed_at and deadline["playbook_id"] == NEVER_DEFAULT)
    ):
        return None, False
    existing = connection.execute(
        f"SELECT observed_at, payload FROM {table} WHERE {scope}", row_key
    ).fetchone()
    prior = json.loads(existing[1]) if existing else None
    if existing and existing[0] > observed_at:
        return None, False
    deadline_revised = False
    if prior and deadline["playbook_id"] == MISSED_HEARING and prior["run_id"] == deadline["run_id"]:
        prior_fact, current_fact = prior["source_fact"], deadline["source_fact"]
        previous_version = prior_fact.get("known_at", "")
        version = current_fact.get("known_at", "")
        notice_updated = version > previous_version
        prior_values = {"first_request_eligibility": facts.UNKNOWN,
                        "missed_hearing_on": current_fact["value"]["missed_hearing_on"], **prior_fact["value"]}
        if version < previous_version or (not notice_updated and prior_values != current_fact["value"]):
            return None, False
        # The reviewed calendar can also correct a deadline for unchanged
        # notice evidence, including deadlines saved before §6-04 support.
        deadline_revised = notice_updated or prior["due_on"] != deadline["due_on"]
    if existing and existing[0] == observed_at and not deadline_revised:
        prior_place = prior["source_fact"]["place"]
        place = deadline["source_fact"]["place"]
        conflicting_hearing = bbl is not None and deadline["playbook_id"] == NEVER_DEFAULT and (
            prior["source_fact"]["value"] != deadline["source_fact"]["value"]
        )
        if conflicting_hearing or any(prior[field] != deadline[field] for field in ("run_id", "due_on")) or (
            prior_place and place and prior_place != place
        ):
            if bbl is not None and deadline["playbook_id"] == NEVER_DEFAULT:
                _withhold_deadline(connection, *key, snapshot_at, bbl=bbl, consent_at=consent_at,
                                   changes=changes, reason="conflicting_evidence")
            return None, False
        if place and not prior_place:
            connection.execute(
                f"UPDATE {table} SET payload = ? WHERE {scope}",
                (json.dumps(deadline), *row_key),
            )
    else:
        if prior is not None and _revision(prior, consent_at) != _revision(deadline, consent_at):
            _invalidate_deadline_lease(connection, prior, observed_at)
        values = (*row_key, observed_at, deadline["due_on"], json.dumps(deadline))
        if bbl is not None:
            values += (consent_at,)
        conflict_columns = "user_id, key_hash" if bbl is None else "user_id, key_hash, bbl"
        connection.execute(
            f"""INSERT INTO {table} VALUES ({', '.join('?' for _ in values)})
               ON CONFLICT({conflict_columns}) DO UPDATE SET
               observed_at = excluded.observed_at, due_on = excluded.due_on, payload = excluded.payload""",
            values,
        )
    connection.execute(f"DELETE FROM {withheld_table} WHERE {scope}", row_key)
    if bbl is not None:
        connection.execute(f"UPDATE {table} SET consent_at = ? WHERE {scope}", (consent_at, *row_key))
    if prior is None:
        change = "new"
    elif deadline["playbook_id"] == NEVER_DEFAULT and prior["run_id"] != deadline["run_id"] and (
        prior["playbook_id"] == NEVER_DEFAULT or deadline["source_fact"]["value"]["hearing_status"] == "RESCHEDULED"
    ):
        change = "rescheduled"
    else:
        change = "unchanged" if prior["run_id"] == deadline["run_id"] and not deadline_revised and not withheld else "updated"
    if deadline["playbook_id"] == MISSED_HEARING and deadline["status"] != "passed":
        inserted = connection.execute("INSERT OR IGNORE INTO missed_notifications VALUES (?, ?)", key)
        connection.execute(
            "INSERT OR IGNORE INTO deadline_event_delivery (event_id, available_at) VALUES (?, ?)",
            (_event_id(deadline, missed=True), observed_at),
        )
        return change, inserted.rowcount == 1
    return change, False


def _deadline_tables(bbl):
    return ("deadlines", "withheld_deadlines") if bbl is None else ("watch_deadlines", "withheld_watch_deadlines")


def run_playbook(
    playbook_id: str,
    trigger: dict[str, Any],
    *,
    user_id: str,
    goal_id: str | None = None,
    now: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Preview a plan from caller-supplied inputs without writing storage.

    Retain the tool's dry_run argument for compatibility. Only the internal
    overnight path persists results after validating evidence and consent.
    """
    clock = _parse_instant(now) if now is not None else datetime.now(timezone.utc)
    if clock is None or not isinstance(trigger, dict):
        return facts.reply(None, "Invalid playbook clock.", [], as_of=now)

    today = _ny_day(clock)
    run_at = now or clock.isoformat()
    if today is None:
        return facts.reply(None, "New York calendar date is UNKNOWN.", [], as_of=run_at)

    if playbook_id not in (NEVER_DEFAULT, MISSED_HEARING):
        return facts.reply(None, "Unknown OATH playbook.", [], as_of=run_at)
    if trigger.get("source") != DATASET or trigger.get("ambiguous", False) is not False:
        return facts.reply(None, "Unconfirmed or ambiguous OATH evidence.", [], as_of=run_at)
    snapshot_at = _parse_instant(trigger.get("as_of"))
    if snapshot_at is None or snapshot_at > clock:
        return facts.reply(None, "Missing or invalid OATH snapshot time.", [], as_of=run_at)
    if clock - snapshot_at > MAX_SNAPSHOT_AGE:
        return {
            **facts.reply(None, "OATH snapshot is older than 48 hours.", [], as_of=run_at),
            "status": "stale",
        }

    key_hash = trigger.get("key_hash")
    if not isinstance(key_hash, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", key_hash):
        return facts.reply(None, "Missing consented summons key hash.", [], as_of=run_at)
    key_hash = key_hash.lower()
    if not isinstance(user_id, str) or not user_id.strip():
        return facts.reply(None, "Missing user for the summons.", [], as_of=run_at)

    hearing_on = parse_sane_date(trigger.get("hearing_date"), today=today)
    status = _oath_code(trigger.get("hearing_status"))
    result = _oath_code(trigger.get("hearing_result"))
    if hearing_on is None:
        return facts.reply(None, "Missing or invalid OATH hearing date.", [], as_of=run_at)

    source_fact = {
        "kind": "oath_hearing",
        "place": {},
        "value": {"hearing_on": hearing_on.isoformat(), "hearing_status": status, "hearing_result": result},
        "source": DATASET,
        "fetched_at": trigger["as_of"],
    }
    evidence = [source_fact]
    run_id = f"run_{playbook_id}_{key_hash}_{hearing_on.isoformat()}"
    if playbook_id == NEVER_DEFAULT:
        if not _confirms_upcoming(status, result) or hearing_on < today:
            return facts.reply(None, "OATH evidence does not establish an upcoming hearing.", [], as_of=run_at)
        due_on = hearing_on - timedelta(days=PREP_DAYS)
        cite = PREP_CITE
        kind = "hearing_preparation"
        urls = [OATH_HEARINGS, OATH_RESCHEDULE]
        dates = {"prepare_by": due_on.isoformat(), "hearing_on": hearing_on.isoformat()}
    else:
        if not _confirms_default(status, result) or hearing_on >= today:
            return facts.reply(None, "OATH evidence does not establish a missed hearing in default.", [], as_of=run_at)
        history = trigger.get("reopening_history")
        if history == "previously_granted":
            return facts.reply(None, "A prior reopening was granted. Contact OATH about options for a later default.", [], as_of=run_at)
        delivered_on = parse_sane_date(trigger.get("default_notice_delivered_on"), today=today)
        if delivered_on is None or not hearing_on <= delivered_on <= today:
            return facts.reply(None, MISSING_NOTICE_REASON, [], as_of=run_at)
        eligibility = "first_request_confirmed" if history == "first_request_confirmed" else facts.UNKNOWN
        raw_recorded_at = trigger.get("default_notice_recorded_at")
        recorded_at = _parse_instant(raw_recorded_at)
        if raw_recorded_at is not None and (
            recorded_at is None or recorded_at > clock
            or (recorded_on := _ny_day(recorded_at)) is None or recorded_on < delivered_on
        ):
            return facts.reply(None, "Default notice evidence has an invalid recording time.", [], as_of=run_at)
        due_on = _first_request_due(delivered_on, trigger.get("holiday_calendar"))
        if due_on is None:
            return facts.reply(None, "The first-request deadline is UNKNOWN without verified legal-holiday coverage.", [], as_of=run_at)
        cite = FIRST_REQUEST_CITE
        kind = "missed_hearing_first_request"
        urls = [OATH_REOPEN]
        dates = {
            "missed_hearing_on": hearing_on.isoformat(),
            "default_notice_delivered_on": delivered_on.isoformat(),
            "days_remaining": max(0, (due_on - today).days),
            "first_request_eligibility": eligibility,
            "time_computation_cite": COMPUTATION_CITE,
            "reasonable_excuse_cite": LATE_REQUEST_CITE,
            "planning_estimate": {
                "due_on": (hearing_on + timedelta(days=75)).isoformat(),
                "cite": OATH_MISSED_HEARING_CITE,
            },
        }
        if due_on < today:
            # The available notice evidence gives a mailing/delivery date,
            # not the decision date and facts needed to compute a late filing date.
            dates["conditional_reopening"] = {"status": "requires_review", "file_by": facts.UNKNOWN,
                                               "cite": LATE_REQUEST_CITE}
        source_fact = {
            "kind": "oath_default_notice",
            "place": {},
            "value": {"default_notice_delivered_on": delivered_on.isoformat(), "first_request_eligibility": eligibility,
                      "missed_hearing_on": hearing_on.isoformat()},
            "source": f"user:{user_id}",
            "fetched_at": recorded_at.isoformat() if recorded_at is not None else run_at,
        }
        if recorded_at is not None:
            source_fact["known_at"] = recorded_at.isoformat(timespec="microseconds")
        evidence.append(source_fact)

    deadline = {
        "deadline_id": "deadline_" + sha256(json.dumps([user_id, key_hash, kind]).encode()).hexdigest(),
        "user_id": user_id,
        "key_type": "summons_number",
        "key_hash": key_hash,
        "kind": kind,
        "due_on": due_on.isoformat(),
        "source_fact": source_fact,
        "cite": cite,
        "confidence": "possible",
        "status": _deadline_status(due_on, today),
        "playbook_id": playbook_id,
        "run_id": run_id,
    }
    reason = "Unofficial summary of public records. OATH decides. Use the official links for your options."
    if playbook_id == MISSED_HEARING and dates["first_request_eligibility"] == facts.UNKNOWN:
        reason += " The date applies only if this is your first request. Reopening history is UNKNOWN."
    if playbook_id == MISSED_HEARING and due_on < today:
        reason += " The 75-day period has passed. " + LATE_REQUEST_CITE["rule"]
    return facts.reply(
        {
            "run_id": run_id,
            "deadlines": [deadline],
            "action_ids": [],
            "status": "dry_run",
            "dates": dates,
            "handoff_urls": urls,
            "notification_due": False,
        },
        reason,
        evidence,
        as_of=run_at,
    )


def deadlines_for(
    user_id: str,
    *,
    keys: list[str] | None = None,
    horizon_days: int = 90,
    now: str | None = None,
    watches=None,
) -> dict[str, Any]:
    """List this user's dates; watch-derived rows require a current trusted watch list."""
    clock = _parse_instant(now) if now is not None else datetime.now(timezone.utc)
    if (
        clock is None or not isinstance(user_id, str) or not user_id.strip()
        or type(horizon_days) is not int or horizon_days < 0
        or (keys is not None and (not isinstance(keys, list) or not all(
            isinstance(key, str) and re.fullmatch(r"[a-fA-F0-9]{64}", key) for key in keys
        )))
    ):
        return facts.reply(None, "Invalid deadline query.", [], as_of=now)
    today = _ny_day(clock)
    if today is None:
        return facts.reply(None, "New York calendar date is UNKNOWN.", [], as_of=now or clock.isoformat())
    through = today + timedelta(days=min(horizon_days, (date.max - today).days))
    selected = None if keys is None else {key.lower() for key in keys}
    with closing(_open_deadlines()) as connection:
        rows = _authorized_deadlines(connection, watches or (), clock, user_id=user_id)
    earliest = (clock - MAX_SNAPSHOT_AGE).isoformat(timespec="microseconds")
    selected_rows = [
        (deadline, observed) for deadline, observed, _ in rows
        if (today.isoformat() <= deadline["due_on"] <= through.isoformat()
            or (deadline["playbook_id"] == NEVER_DEFAULT and deadline["due_on"] < today.isoformat()
                and today.isoformat() <= deadline["source_fact"]["value"]["hearing_on"] <= through.isoformat()))
        and (selected is None or deadline["key_hash"] in selected)
    ]
    deadlines = [deadline for deadline, observed in selected_rows if observed >= earliest]
    stale = len(deadlines) != len(selected_rows)
    deadlines.sort(key=lambda deadline: (deadline["due_on"], deadline["key_hash"]))
    for deadline in deadlines:
        deadline["status"] = _deadline_status(date.fromisoformat(deadline["due_on"]), today)
    evidence = [deadline["source_fact"] for deadline in deadlines]
    # An empty query result comes from the local index, rather than missing OATH evidence.
    reply = facts.reply(deadlines, "Stored deadlines in the requested date range.", evidence, as_of=now or clock.isoformat())
    if stale:
        return {**reply, "answer": deadlines, "status": "stale",
                "reason": "Some OATH deadlines were withheld because the snapshot is older than 48 hours."}
    return {**reply, "answer": deadlines}


def _consented_bbls(watches, clock, *, withdrawals=None):
    matched = {}
    revoked = {}
    for watch in watches:
        if not isinstance(watch, dict) or watch.get("key_type") != "bbl":
            continue
        bbl, owner = watch.get("key_value"), watch.get("owner")
        if (
            not isinstance(bbl, str) or not re.fullmatch(r"[1-5][0-9]{9}", bbl)
            or not isinstance(owner, str) or not owner.strip()
        ):
            continue
        inactive = watch.get("active", True) is not True
        timestamps = [watch[field] for field in ("withdrawn_at", "revoked_at")
                      if field in watch and (inactive or watch[field] is not None)]
        if inactive or timestamps:
            # An inactive record closes its grant. Missing or invalid timing
            # cannot prove it predates a replacement grant. Explicit
            # withdrawals take precedence over an out-of-date active flag.
            instants = [_parse_instant(value) for value in timestamps or [watch.get("consent_at")]]
            fence = (max(instants).isoformat(timespec="microseconds")
                     if all(instant is not None and instant <= clock for instant in instants) else "~")
            revoked[bbl, owner] = max(revoked.get((bbl, owner), ""), fence)
        if inactive:
            continue
        consent = _parse_instant(watch.get("consent_at"))
        expiry = _parse_instant(watch.get("expires_at"))
        if (
            consent is None or consent > clock
            or (watch.get("expires_at") is not None and (expiry is None or expiry <= clock))
            or consent.isoformat(timespec="microseconds") <= (withdrawals or {}).get((owner, bbl), "")
        ):
            continue
        owners = matched.setdefault(bbl, {})
        owners[owner] = max(owners.get(owner, ""), consent.isoformat(timespec="microseconds"))
    for (bbl, owner), fence in revoked.items():
        if bbl in matched and matched[bbl].get(owner, "") <= fence:
            matched[bbl].pop(owner, None)
    return {bbl: owners for bbl, owners in matched.items() if owners}


def _active_watches(connection, watches, clock):
    withdrawals = {(user, bbl): stamp for user, bbl, stamp in connection.execute("SELECT * FROM watch_withdrawals")}
    active = _consented_bbls(watches, clock, withdrawals=withdrawals)
    # An older watch list cannot overwrite evidence recorded under a newer grant.
    for table in ("watch_deadlines", "withheld_watch_deadlines", "watch_default_notice_alerts"):
        rows = connection.execute(f"SELECT user_id, bbl, MAX(consent_at) FROM {table} GROUP BY user_id, bbl")
        for user, bbl, granted in rows:
            owners = active.get(bbl, {})
            if user in owners and owners[user] < granted:
                del owners[user]
    return {bbl: owners for bbl, owners in active.items() if owners}


def _authorized_deadlines(connection, watches, clock, *, user_id=None):
    """Read consent-bound rows only. Legacy direct writes stay quarantined on disk."""
    current = clock.isoformat(timespec="microseconds")
    active = _active_watches(connection, watches, clock)
    candidates = {}
    user_filter = "AND d.user_id = ?" if user_id is not None else ""
    arguments = (current, current) if user_id is None else (current, current, user_id)
    rows = connection.execute(
        f"""SELECT d.user_id, d.key_hash, d.observed_at, d.payload, d.bbl, d.consent_at
            FROM watch_deadlines AS d WHERE d.observed_at <= ?
            AND COALESCE(json_extract(d.payload, '$.source_fact.known_at'), '') <= ? {user_filter}
            AND NOT EXISTS (SELECT 1 FROM withheld_watch_deadlines AS w
                            WHERE w.user_id = d.user_id AND w.key_hash = d.key_hash AND w.bbl = d.bbl
                            AND w.observed_at >= d.observed_at)""",
        arguments,
    )
    for owner, key, observed, payload, bbl, consent_at in rows:
        grant = active.get(bbl, {}).get(owner)
        if grant is None or consent_at != grant:
            continue
        previous = candidates.get((owner, key))
        if previous is None or observed > previous[1]:
            candidates[(owner, key)] = (json.loads(payload), observed, grant)
    return list(candidates.values())


def withdraw_watch_consent(user_id: str, bbl: str, *, now: str) -> int:
    """Delete this user's watch-derived rows for one lot and fence off stale consent."""
    clock = _parse_instant(now)
    if (
        clock is None or not isinstance(user_id, str) or not user_id.strip()
        or not isinstance(bbl, str) or not re.fullmatch(r"[1-5][0-9]{9}", bbl)
    ):
        raise ValueError("Withdrawal requires a user, BBL, and timestamp.")
    stamp = clock.isoformat(timespec="microseconds")
    with closing(_open_deadlines()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        changed = connection.execute(
            """INSERT INTO watch_withdrawals VALUES (?, ?, ?)
               ON CONFLICT(user_id, bbl) DO UPDATE SET withdrawn_at = excluded.withdrawn_at
               WHERE excluded.withdrawn_at > watch_withdrawals.withdrawn_at""",
            (user_id, bbl, stamp),
        )
        if not changed.rowcount:
            return 0
        scope = (user_id, bbl, stamp)
        # The outbox holds only opaque IDs and lease metadata. Keeping those
        # rows lets an in-flight acceptance finish and preserves deduplication.
        # New dispatches still need a currently authorized deadline.
        connection.execute(
            "DELETE FROM withheld_watch_deadlines WHERE user_id = ? AND bbl = ? AND consent_at <= ?", scope
        )
        connection.execute(
            "DELETE FROM watch_default_notice_alerts WHERE user_id = ? AND bbl = ? AND consent_at <= ?", scope
        )
        return connection.execute(
            "DELETE FROM watch_deadlines WHERE user_id = ? AND bbl = ? AND consent_at <= ?", scope
        ).rowcount


def _summons_hash(secret, ticket):
    return hmac.new(secret, b"oath-summons:" + ticket.encode("utf-8"), sha256).hexdigest()


def _default_notice_event_id(user_id, key_hash, hearing_on):
    return sha256(json.dumps([DEFAULT_NOTICE_ALERT, user_id, key_hash, hearing_on]).encode()).hexdigest()


def _set_default_notice_alert(connection, key, stamp, consent_at, hearing_on, *, fence=False):
    prior = connection.execute(
        """SELECT observed_at, hearing_on FROM watch_default_notice_alerts
           WHERE user_id = ? AND key_hash = ? AND bbl = ?""", key,
    ).fetchone()
    if prior is None and hearing_on is None and not fence:
        return
    if prior and prior[0] > stamp:
        return
    if prior and prior[0] == stamp and prior[1] != hearing_on:
        # Conflicting copies of one publication cannot establish an alert.
        hearing_on = None
    if prior and prior[1] and prior[1] != hearing_on:
        connection.execute(
            """UPDATE deadline_event_delivery SET lease_token = NULL, available_at = ?
               WHERE event_id = ? AND delivered = 0 AND lease_token IS NOT NULL""",
            (stamp, _default_notice_event_id(*key[:2], prior[1])),
        )
    connection.execute(
        """INSERT INTO watch_default_notice_alerts VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(user_id, key_hash, bbl) DO UPDATE SET observed_at = excluded.observed_at,
           consent_at = excluded.consent_at, hearing_on = excluded.hearing_on""",
        (*key, stamp, consent_at, hearing_on),
    )
    if hearing_on:
        connection.execute(
            "INSERT OR IGNORE INTO deadline_event_delivery (event_id, available_at) VALUES (?, ?)",
            (_default_notice_event_id(*key[:2], hearing_on), stamp),
        )


def _withhold_deadline(connection, user_id, key_hash, observed, *, bbl, consent_at, changes,
                       reason, change="needs_review", alert_hearing=None, preserve_missed_on=None):
    stamp = observed.isoformat(timespec="microseconds")
    key = (user_id, key_hash, bbl)
    visible = connection.execute(
        """SELECT d.payload, d.observed_at FROM watch_deadlines AS d
           WHERE d.user_id = ? AND d.key_hash = ? AND d.bbl = ? AND d.consent_at = ? AND d.observed_at <= ?
           AND NOT EXISTS (SELECT 1 FROM withheld_watch_deadlines AS w
                           WHERE w.user_id = d.user_id AND w.key_hash = d.key_hash AND w.bbl = d.bbl
                           AND w.observed_at >= d.observed_at)""",
        (*key, consent_at, stamp),
    ).fetchone()
    prior = json.loads(visible[0]) if visible else None
    if preserve_missed_on is not None:
        # An unavailable notice feed is not a withdrawal. It cannot refresh
        # a notice-backed deadline, but an OATH revision can still retire it.
        obsolete_deadline = prior and (
            prior["playbook_id"] != MISSED_HEARING
            or prior["source_fact"]["value"].get("missed_hearing_on") != preserve_missed_on
        )
        obsolete_alert = connection.execute(
            """SELECT 1 FROM watch_default_notice_alerts
               WHERE user_id = ? AND key_hash = ? AND bbl = ? AND consent_at = ?
               AND observed_at <= ? AND hearing_on <> ?""",
            (*key, consent_at, stamp, preserve_missed_on),
        ).fetchone()
        if not obsolete_deadline and not obsolete_alert:
            return False
    cursor = connection.execute(
        """INSERT INTO withheld_watch_deadlines
           SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (
               SELECT 1 FROM watch_deadlines WHERE user_id = ? AND key_hash = ? AND bbl = ? AND observed_at > ?
           )
           ON CONFLICT(user_id, key_hash, bbl) DO UPDATE SET observed_at = excluded.observed_at, consent_at = excluded.consent_at
           WHERE excluded.observed_at >= withheld_watch_deadlines.observed_at""",
        (*key, stamp, consent_at, *key, stamp),
    )
    if cursor.rowcount:
        if visible and visible[1] == stamp:
            alert_hearing = None
        _set_default_notice_alert(connection, key, stamp, consent_at, alert_hearing, fence=True)
    if cursor.rowcount and prior:
        _invalidate_deadline_lease(connection, prior, stamp)
        if changes is not None:
            changes.append({"change": change, "deadline_id": prior["deadline_id"], "user_id": user_id,
                            "reason": reason, "notification_due": False})
    return cursor.rowcount == 1


def _overnight(connection, snapshot, watches, now, key_secret, default_notices=None, holiday_calendar=None):
    clock = _parse_instant(now)
    as_of = snapshot.get("as_of")
    observed = _parse_instant(as_of)
    rows = snapshot.get("oath_rows")
    if (
        clock is None or observed is None or not isinstance(rows, list)
        or len(rows) > MAX_OATH_SNAPSHOT_ROWS
        or (snapshot.get("dataset_id") != DATASET and snapshot.get("origin") != "synthetic")
        or not isinstance(key_secret, bytes) or len(key_secret) < 32
    ):
        raise ValueError("Overnight checks require an OATH snapshot, replay clock and stable secret.")
    if observed > clock or clock - observed > MAX_SNAPSHOT_AGE:
        return {"status": "unusable_snapshot", "changes": [], "reason": "OATH snapshot is stale or future-dated."}
    by_ticket = {}
    for row in rows:
        if isinstance(row, dict) and (ticket := _ticket_number(row.get("ticket_number"))):
            by_ticket.setdefault(ticket, []).append(row)

    changes = []
    unknown_defaults = []
    notice_snapshot_unavailable = False
    today = _ny_day(clock)
    if today is None:
        return {"status": "unusable_clock", "changes": []}
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        by_bbl = _active_watches(connection, watches, clock)
        collected_at = _parse_instant(snapshot.get("fetch_started_at"))
        if collected_at is not None:
            cutoff = collected_at.isoformat(timespec="microseconds")
            by_bbl = {bbl: {owner: grant for owner, grant in owners.items() if grant <= cutoff}
                      for bbl, owners in by_bbl.items()}
        for location, owners in by_bbl.items():
            for owner, consent_at in owners.items():
                for table in (*_deadline_tables(location), "watch_default_notice_alerts"):
                    connection.execute(
                        f"DELETE FROM {table} WHERE user_id = ? AND bbl = ? AND consent_at != '' AND consent_at < ?",
                        (owner, location, consent_at),
                    )
        # Only the recorder can attest complete lot coverage. A missing ticket
        # in a partial selection is no evidence that its hearing changed.
        complete = snapshot.get("complete_bbls")
        complete = set(complete) if isinstance(complete, list) and all(isinstance(bbl, str) for bbl in complete) else set()
        incomplete = snapshot.get("incomplete_bbls")
        if isinstance(incomplete, dict):
            complete.difference_update(incomplete)
        if complete:
            seen = {(derive_bbl(row), _summons_hash(key_secret, ticket)) for ticket, matches in by_ticket.items() for row in matches}
            if snapshot.get("origin") != "synthetic":
                # Older collectors could report complete coverage for an
                # empty location query. Require a corroborating lot match.
                complete &= {bbl for bbl, _ in seen}
            for location in sorted(complete & by_bbl.keys()):
                for owner, consent_at in by_bbl[location].items():
                    scope = (owner, location, observed.isoformat(timespec="microseconds"))
                    prior = connection.execute(
                        """SELECT key_hash FROM watch_deadlines WHERE user_id = ? AND bbl = ? AND observed_at < ?
                           UNION SELECT key_hash FROM watch_default_notice_alerts
                           WHERE user_id = ? AND bbl = ? AND observed_at < ? AND hearing_on IS NOT NULL
                           ORDER BY key_hash""",
                        (*scope, *scope),
                    ).fetchall()
                    for (key_hash,) in prior:
                        if (location, key_hash) not in seen:
                            _withhold_deadline(connection, owner, key_hash, observed, bbl=location, consent_at=consent_at,
                                               changes=changes, change="removed", reason="missing_from_complete_snapshot")
        for ticket, matches in sorted(by_ticket.items()):
            locations = {derive_bbl(row) for row in matches} - {None}
            watched = locations & by_bbl.keys()
            if not watched:
                continue
            key_hash = _summons_hash(key_secret, ticket)
            bbl = min(watched)
            date_value = matches[0].get("hearing_date")
            statuses = {(_oath_code(row.get("hearing_status")), _oath_code(row.get("hearing_result"))) for row in matches}
            report = {"subject_key": {"type": "bbl", "value": bbl},
                      "claim": {"summons_number": ticket, "hearing_date": date_value}}
            verified = verify_summons(report, {"oath_rows": matches, "as_of": as_of, "now": now})
            if len(locations) != 1 or len(statuses) != 1 or verified["result"] != "verified":
                for location in sorted(watched):
                    for user_id, consent_at in sorted(by_bbl[location].items()):
                        _withhold_deadline(connection, user_id, key_hash, observed, bbl=location, consent_at=consent_at,
                                           changes=changes, reason="conflicting_evidence" if len(matches) > 1
                                           else "insufficient_evidence")
                continue
            status, result = next(iter(statuses))
            hearing_on = parse_sane_date(date_value, today=today)
            missed = _confirms_default(status, result) and hearing_on is not None and hearing_on < today
            playbook_id = MISSED_HEARING if missed else NEVER_DEFAULT
            for user_id in sorted(by_bbl[bbl]):
                consent_at = by_bbl[bbl][user_id]
                trigger = {
                    "source": DATASET, "as_of": as_of, "key_hash": key_hash, "hearing_date": date_value,
                    "hearing_status": status, "hearing_result": result,
                }
                if missed:
                    if default_notices is None:
                        notice_snapshot_unavailable = True
                        _withhold_deadline(connection, user_id, key_hash, observed, bbl=bbl, consent_at=consent_at,
                                           changes=changes, reason="notice_snapshot_unavailable",
                                           preserve_missed_on=hearing_on.isoformat())
                        continue
                    notice = default_notices.get((user_id, key_hash))
                    if (
                        isinstance(notice, dict) and notice.get("source") == f"user:{user_id}"
                        and parse_sane_date(notice.get("missed_hearing_on"), today=today) == hearing_on
                    ):
                        trigger["default_notice_delivered_on"] = notice.get("default_notice_delivered_on")
                        trigger["default_notice_recorded_at"] = notice.get("recorded_at")
                        trigger["reopening_history"] = notice.get("reopening_history")
                    trigger["holiday_calendar"] = holiday_calendar
                reply = run_playbook(playbook_id, trigger, user_id=user_id, now=now, dry_run=True)
                if reply["answer"] == facts.UNKNOWN:
                    alert_hearing = hearing_on.isoformat() if missed and reply["reason"] == MISSING_NOTICE_REASON else None
                    withheld = _withhold_deadline(connection, user_id, key_hash, observed, bbl=bbl,
                                                  consent_at=consent_at, changes=changes,
                                                  reason="insufficient_evidence", alert_hearing=alert_hearing)
                    if missed and withheld:
                        unknown_defaults.append({
                            "user_id": user_id, "key_hash": key_hash, "hearing_on": hearing_on.isoformat(),
                            "deadline": facts.UNKNOWN, "notification_due": False,
                            "notice_date_needed": alert_hearing is not None,
                            "handoff_urls": [OATH_REOPEN if alert_hearing is not None else FIRST_REQUEST_CITE["url"]],
                            "reason": reply["reason"],
                        })
                    continue
                answer = reply["answer"]
                deadline = answer["deadlines"][0]
                deadline["source_fact"]["place"] = {"bbl": bbl}
                change, notification_due = _store_deadline(connection, deadline, observed, bbl=bbl, consent_at=consent_at,
                                                           changes=changes)
                if change is not None:
                    _set_default_notice_alert(connection, (user_id, key_hash, bbl),
                                              observed.isoformat(timespec="microseconds"), consent_at, None)
                if change is not None and (change != "unchanged" or notification_due):
                    item = {"change": change, "hearing_on": hearing_on.isoformat(), "deadline": deadline}
                    if missed:
                        item["notification_due"] = notification_due
                        item["handoff_urls"] = answer["handoff_urls"]
                        item["first_request_eligibility"] = answer["dates"]["first_request_eligibility"]
                        item["reason"] = reply["reason"]
                    changes.append(item)
    result = {"status": "ok", "changes": changes}
    if unknown_defaults:
        result["unknown_defaults"] = unknown_defaults
    if notice_snapshot_unavailable:
        result["notice_snapshot_status"] = "unavailable"
    return result


def run_overnight_checks(snapshot, watches, *, now: str, key_secret: bytes, default_notices=None, holiday_calendar=None):
    """Match saved rows to active, consented BBL subscriptions and store deadlines.

    Watches must be resolved to individual user owners by the caller. Snapshot
    tickets must be comparable across runs. The secret stays outside SQLite.

    Supply the full current set of authorized notices for the watched scope
    on each run. A mapping is a replacement snapshot, not a patch: an omitted
    key (or a key explicitly set to None) clears previous notice evidence.
    Use {} only when the trusted source confirms there are no current notices.
    Use default_notices=None or omit the argument if the notice source is
    unavailable. A still-matching stored deadline or alert then keeps its
    existing freshness limit; no new notice-based deadline or alert is made.
    The result reports notice_snapshot_status="unavailable" if this affects
    a confirmed default. Changed or conflicting OATH evidence still withholds.

    Only pass default_notices from a trusted notice source, keyed by
    (user_id, summons key_hash). Each entry identifies the source as
    "user:<user_id>", the missed_hearing_on and default_notice_delivered_on.
    Notice corrections require a newer recorded_at independent of the OATH
    publication time. Pass reopening_history only when known, and a trusted
    holiday_calendar covering the filing date.
    OATH snapshot rows cannot supply a notice date. Notification flags indicate
    first discovery. Use reserve_missed_hearing_notifications for delivery of
    both calculated deadlines and check-your-notice alerts without a deadline.
    A withheld deadline yields a non-delivery change with the owner, opaque
    deadline ID and a reason code. Missing rows in complete coverage yield
    removed; conflicting or insufficient evidence yields needs_review.
    """
    if not _valid_operational_snapshot(snapshot, _parse_instant(now)):
        raise ValueError("Operational checks require a private OATH snapshot with protected ticket identifiers.")
    if default_notices is not None and not isinstance(default_notices, Mapping):
        raise ValueError("Trusted default notices must be supplied as a keyed mapping.")
    with closing(_open_deadlines()) as connection:
        return _overnight(connection, snapshot, watches, now, key_secret, default_notices, holiday_calendar)


def _valid_operational_snapshot(snapshot, clock):
    if not isinstance(snapshot, dict) or clock is None:
        return False
    rows = snapshot.get("oath_rows")
    collected_at = _parse_instant(snapshot.get("fetch_started_at"))
    return (
        isinstance(rows, list) and len(rows) <= MAX_OATH_SNAPSHOT_ROWS
        and snapshot.get("origin") == "official_nyc_open_data" and snapshot.get("dataset_id") == DATASET
        and snapshot.get("data_class") == PRIVATE_OPERATIONAL and snapshot.get("identifier_scheme") == OPERATIONAL_TICKET_SCHEME
        and collected_at is not None and collected_at <= clock
        and all(isinstance(row, dict) and PROTECTED_TICKET_PATTERN.fullmatch(_ticket_number(row.get("ticket_number")))
                and derive_bbl(row) is not None for row in rows)
    )


def _event_id(deadline, *, missed):
    if missed:
        # The food-carts specification calls for one missed-hearing card per summons.
        identity = ["missed_hearing", deadline["user_id"], deadline["key_hash"]]
        return sha256(json.dumps(identity).encode()).hexdigest()
    return sha256(f"deadline.due:{deadline['deadline_id']}:{deadline['run_id']}".encode()).hexdigest()


def _invalidate_deadline_lease(connection, deadline, available_at):
    event_id = _event_id(deadline, missed=deadline["playbook_id"] == MISSED_HEARING)
    connection.execute(
        """UPDATE deadline_event_delivery SET lease_token = NULL, available_at = ?
           WHERE event_id = ? AND delivered = 0 AND lease_token IS NOT NULL""",
        (available_at, event_id),
    )


def _revision(deadline, consent_at):
    evidence = deadline["source_fact"]
    fields = [deadline["run_id"], deadline["due_on"], evidence["place"], evidence["value"], evidence.get("known_at"), consent_at]
    return sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _delivery_candidates(connection, watches, clock, today, *, missed, horizon_days):
    watches = tuple(watches)
    through = today + timedelta(days=min(horizon_days, (date.max - today).days))
    earliest = (clock - MAX_SNAPSHOT_AGE).isoformat(timespec="microseconds")
    rows = _authorized_deadlines(connection, watches, clock)
    for deadline, observed, consent_at in sorted(rows, key=lambda row: (row[0]["due_on"], row[0]["deadline_id"])):
        due = date.fromisoformat(deadline["due_on"])
        if observed < earliest or deadline["playbook_id"] != (MISSED_HEARING if missed else NEVER_DEFAULT):
            continue
        if missed:
            if due < today:
                continue
        else:
            # The preparation target may have passed while the hearing is still
            # actionable. Date-only evidence allows same-day delivery, but no
            # assumption about a hearing time and no delivery after that day.
            hearing_on = parse_sane_date(deadline["source_fact"]["value"]["hearing_on"], today=today)
            if hearing_on is None or hearing_on < today or due > through:
                continue
        deadline["status"] = _deadline_status(due, today)
        routing = {"kind": "missed_hearing_notification"} if missed else {"topic": "deadline.due"}
        yield _event_id(deadline, missed=missed), deadline, _revision(deadline, consent_at), routing
    if missed:
        yield from _default_notice_candidates(connection, watches, clock, earliest)


def _default_notice_candidates(connection, watches, clock, earliest):
    active = _active_watches(connection, watches, clock)
    current = clock.isoformat(timespec="microseconds")
    rows = connection.execute(
        """SELECT user_id, key_hash, bbl, consent_at, hearing_on FROM watch_default_notice_alerts
           WHERE hearing_on IS NOT NULL AND observed_at BETWEEN ? AND ?
           ORDER BY user_id, key_hash, bbl""", (earliest, current),
    )
    for owner, key_hash, bbl, consent_at, hearing_on in rows:
        if active.get(bbl, {}).get(owner) != consent_at:
            continue
        event_id = _default_notice_event_id(owner, key_hash, hearing_on)
        revision = sha256(json.dumps([event_id, bbl, consent_at]).encode()).hexdigest()
        payload = {"user_id": owner, "hearing_on": hearing_on, "source": DATASET, "guidance_url": OATH_REOPEN,
                   "message": "OATH lists a default. If you are the respondent, check the default decision for its mailing or hand-delivery date."}
        yield event_id, payload, revision, {"kind": DEFAULT_NOTICE_ALERT}


def _reserve_events(watches, *, now, horizon_days, limit, missed):
    clock = _parse_instant(now)
    if clock is None or type(horizon_days) is not int or not 0 <= horizon_days <= 90 or type(limit) is not int or limit < 1:
        raise ValueError("Invalid deadline event reservation.")
    today = _ny_day(clock)
    if today is None:
        raise ValueError("New York calendar date is UNKNOWN.")
    current = clock.isoformat(timespec="microseconds")
    expires = (clock + EVENT_LEASE_DURATION).isoformat(timespec="microseconds")
    events = []
    with closing(_open_deadlines()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        candidates = _delivery_candidates(connection, watches, clock, today, missed=missed, horizon_days=horizon_days)
        for event_id, payload, revision, routing in candidates:
            token = f"{uuid4().hex}.{revision}"
            if missed:
                cursor = connection.execute(
                    """UPDATE deadline_event_delivery SET available_at = ?, lease_token = ?
                       WHERE event_id = ? AND delivered = 0 AND available_at <= ?""",
                    (expires, token, event_id, current),
                )
            else:
                cursor = connection.execute(
                    """INSERT INTO deadline_event_delivery (event_id, available_at, lease_token) VALUES (?, ?, ?)
                   ON CONFLICT(event_id) DO UPDATE SET available_at = excluded.available_at,
                   lease_token = excluded.lease_token
                   WHERE delivered = 0 AND available_at <= ?""",
                    (event_id, expires, token, current),
                )
            if cursor.rowcount:
                envelope = {"event_id": event_id, "lease_token": token, "payload": payload, **routing}
                events.append(envelope)
                if len(events) == limit:
                    break
    return events


def reserve_deadline_events(watches, *, now: str, horizon_days: int = 1, limit: int = 100):
    """Lease preparation events, including overdue prep through the NYC hearing day."""
    return _reserve_events(watches, now=now, horizon_days=horizon_days, limit=limit, missed=False)


def reserve_missed_hearing_notifications(watches, *, now: str, limit: int = 100):
    """Lease pending missed-hearing notices. The adapter maps them to brief cards."""
    return _reserve_events(watches, now=now, horizon_days=0, limit=limit, missed=True)


def dispatch_deadline_event(event, watches, *, now: str, accept) -> bool:
    """Revalidate immediately before delivery and acknowledge only durable acceptance.

    The trusted adapter must return True only after durable acceptance of the
    supplied ID. Keep acceptance bounded and do not reenter deadline storage.
    The outbox and its consumers must deduplicate that ID.
    """
    clock = _parse_instant(now)
    today = _ny_day(clock) if clock is not None else None
    if today is None:
        raise ValueError("Invalid deadline delivery clock.")
    event_id, token = event["event_id"], event["lease_token"]
    missed = event.get("kind") in ("missed_hearing_notification", DEFAULT_NOTICE_ALERT)
    dispatch_token = uuid4().hex
    with closing(_open_deadlines()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        lease = connection.execute(
            """UPDATE deadline_event_delivery SET lease_token = ?, available_at = ?
               WHERE event_id = ? AND lease_token = ? AND delivered = 0 AND available_at > ?""",
            (dispatch_token, (clock + EVENT_LEASE_DURATION).isoformat(timespec="microseconds"),
             event_id, token, clock.isoformat(timespec="microseconds")),
        )
        if lease.rowcount != 1:
            return False
    try:
        with closing(_open_deadlines()) as connection, connection:
            # Serialize local withdrawal and revision writes with acceptance.
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute(
                "SELECT 1 FROM deadline_event_delivery WHERE event_id = ? AND lease_token = ? AND delivered = 0",
                (event_id, dispatch_token),
            ).fetchone():
                return False
            candidates = _delivery_candidates(connection, watches, clock, today, missed=missed, horizon_days=90)
            matched = next(((payload, routing) for key, payload, revision, routing in candidates
                            if key == event_id and token.endswith(f".{revision}")
                            and all(event.get(field) == value for field, value in routing.items())), None)
            accepted = False
            if matched is not None:
                payload, routing = matched
                accepted = accept({"event_id": event_id, "payload": payload, **routing}) is True
            _finish_deadline_event(connection, event_id, dispatch_token, delivered=accepted, clock=clock)
            return accepted
    except Exception:
        with closing(_open_deadlines()) as connection, connection:
            _finish_deadline_event(connection, event_id, dispatch_token, delivered=False, clock=clock)
        raise


def _finish_deadline_event(connection, event_id, lease_token, *, delivered, clock):
    """Acknowledge durable bus acceptance or schedule a retry in one minute."""
    available = (clock + timedelta(minutes=1)).isoformat(timespec="microseconds")
    connection.execute(
        """UPDATE deadline_event_delivery SET available_at = ?, lease_token = NULL, delivered = ?
           WHERE event_id = ? AND lease_token = ? AND delivered = 0""",
        (available, int(delivered), event_id, lease_token),
    )


def backtest_lead_time(frames, watches, labels, *, key_secret: bytes):
    """Score first detection against independently labelled synthetic hearing dates."""
    frames = tuple(frames)
    if any(frame["snapshot"].get("origin") != "synthetic" for frame in frames):
        raise ValueError("This backtest accepts only labelled synthetic snapshots.")
    return _score_lead_time(frames, watches, labels, key_secret=key_secret, origin="synthetic")


def backtest_historical_lead_time(frames, watches, labels, *, key_secret: bytes):
    """Locally score first detection in consented, independently labelled recorded history.

    The host must verify opaque snapshot and label references against the
    respective archives and confirm consent for retention and replay.
    Supply the archived watch list in each frame and pass watches=None if
    consent changed. A shared watch list is for a stable scope across frames.
    """
    if not isinstance(frames, list) or not 2 <= len(frames) <= 500:
        raise ValueError("Historical lead time needs at least two recorded snapshots.")
    observed_captures, snapshot_refs = set(), set()
    for frame in frames:
        if not isinstance(frame, dict):
            raise ValueError("Invalid historical capture.")
        if watches is None and not isinstance(frame.get("watches"), list):
            raise ValueError("Historical lead time requires archived consent for each capture.")
        if watches is not None and "watches" in frame:
            raise ValueError("Historical lead time cannot mix shared and per-capture consent.")
        now = _parse_instant(frame.get("now"))
        snapshot = frame.get("snapshot")
        if not _valid_operational_snapshot(snapshot, now):
            raise ValueError("Historical lead time requires protected operational snapshots.")
        source, started, fetched = (_parse_instant(snapshot.get(key)) for key in ("as_of", "fetch_started_at", "fetched_at"))
        ref = frame.get("snapshot_ref")
        if (source is None or fetched is None or not source <= started <= fetched <= now
            or not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ref)):
            raise ValueError("Historical lead time requires recorded capture clocks and snapshot references.")
        if fetched in observed_captures or ref in snapshot_refs:
            raise ValueError("Historical lead time requires distinct recorded captures and references.")
        observed_captures.add(fetched)
        snapshot_refs.add(ref)
    if not isinstance(labels, list) or not 1 <= len(labels) <= 500:
        raise ValueError("Historical lead time requires independent labels.")
    identities = set()
    latest_capture = max(observed_captures).date()
    for label in labels:
        if not isinstance(label, dict):
            raise ValueError("Invalid historical label.")
        owner, ticket, hearing, ref = (label.get(key) for key in ("user_id", "ticket_number", "hearing_on", "label_ref"))
        day = parse_sane_date(hearing, today=latest_capture)
        if (not isinstance(owner, str) or not owner.strip() or not isinstance(ticket, str)
            or not PROTECTED_TICKET_PATTERN.fullmatch(ticket)
            or day is None or hearing != day.isoformat() or not isinstance(ref, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ref) or _parse_instant(label.get("labelled_at")) is None
            or (owner, ticket, hearing) in identities):
            raise ValueError("Historical lead time labels must be unique, protected, and traceable.")
        identities.add((owner, ticket, hearing))
    return _score_lead_time(frames, watches, labels, key_secret=key_secret, origin="official_history")


def _score_lead_time(frames, watches, labels, *, key_secret, origin):
    shared_watches = tuple(watches) if watches is not None else None
    detected = {}
    with closing(sqlite3.connect(":memory:")) as connection:
        _initialize_deadlines(connection)
        for frame in sorted(frames, key=lambda item: _parse_instant(item["now"])):
            snapshot, now = frame["snapshot"], frame["now"]
            frame_watches = frame["watches"] if shared_watches is None else shared_watches
            for item in _overnight(connection, snapshot, frame_watches, now, key_secret)["changes"]:
                deadline = item.get("deadline")
                if deadline is None or deadline["playbook_id"] != NEVER_DEFAULT:
                    continue
                key = (deadline["user_id"], deadline["key_hash"], item["hearing_on"])
                detected.setdefault(key, _ny_day(_parse_instant(now)))
    lead_days = []
    for label in labels:
        hearing = date.fromisoformat(label["hearing_on"])
        observed = detected.get((label["user_id"], _summons_hash(key_secret, label["ticket_number"]), hearing.isoformat()))
        if observed is not None:
            lead_days.append((hearing - observed).days)
    return {
        "origin": origin, "labelled": len(labels), "detected": len(lead_days),
        "before_hearing": sum(days > 0 for days in lead_days),
        "median_lead_days": median(lead_days) if lead_days else None,
    }
