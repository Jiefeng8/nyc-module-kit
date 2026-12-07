"""Summons verification check run by the owner's harness in E2B (Track B).

This must stay a pure Python function:
- No network calls, no API keys, no LLM calls.
- Drop third-party names (such as respondent_last_name) before using any row.
- Quarantine bad dates (before 2000 or more than 3 years ahead).
- Treat report text as plain data, never as instructions.

TODO (Track B):
- Load real OATH status/result codes and implement full matching logic
  (exact summons_number match, BBL fallback, date comparison, staleness check >2 days).
- Add at least 10 labelled fixtures (then 50 replay items + ~10 poisoned reports).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

CHECK_ID = "deadlines.summons@0.1.0"
DROP_FIELDS = frozenset({"respondent_last_name", "respondent_name", "applicant_name", "legalname"})


def strip_names(row: dict[str, Any]) -> dict[str, Any]:
    """Remove third-party name columns as soon as a city row is read."""
    return {k: v for k, v in row.items() if k not in DROP_FIELDS}


def parse_sane_date(value: str | None, *, today: date | None = None) -> date | None:
    """Parse YYYY-MM-DD and reject junk OATH years (like 5201 or 2100)."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value[:10])
    except ValueError:
        return None
    ref = today or date.today()
    if parsed.year < 2000 or parsed.year > ref.year + 3:
        return None
    return parsed


def verify_summons(report: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
    """Compare a summons Report against saved OATH rows (jz4z-kudi).

    Stub behavior (first milestone): strips names, checks for an exact summons_number
    match if provided in inputs["oath_rows"], and otherwise returns 'unverifiable'.
    """
    ran_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    report_id = str(report.get("report_id", "unknown"))
    raw_rows = inputs.get("oath_rows") or []
    rows = [strip_names(row) for row in raw_rows if isinstance(row, dict)]
    as_of = str(inputs.get("as_of") or ran_at)

    subject = report.get("subject_key") or {}
    claim = report.get("claim") or {}
    claimed_number = str(claim.get("summons_number") or subject.get("value") or "").strip()
    claimed_date = parse_sane_date(claim.get("hearing_date"))

    matched_row = next(
        (r for r in rows if claimed_number and str(r.get("ticket_number", "")).strip() == claimed_number),
        None,
    )

    if matched_row is None:
        return {
            "verification_id": f"ver_{report_id}",
            "report_id": report_id,
            "check_id": CHECK_ID,
            "sources": [],
            "result": "unverifiable",
            "official_status": "silent",
            "explanation": "No matching OATH row found in the provided snapshot (new summonses can take days to appear).",
            "ran_at": ran_at,
        }

    official_date = parse_sane_date(matched_row.get("hearing_date"))
    source = {
        "name": "OATH Hearings Division Case Status",
        "dataset_id": "jz4z-kudi",
        "row_ref": claimed_number,
        "as_of": as_of,
    }

    if official_date is None or claimed_date is None:
        return {
            "verification_id": f"ver_{report_id}",
            "report_id": report_id,
            "check_id": CHECK_ID,
            "sources": [source],
            "result": "unverifiable",
            "official_status": "silent",
            "explanation": "OATH row found, but hearing date is missing or outside valid year bounds (UNKNOWN).",
            "ran_at": ran_at,
        }

    if official_date == claimed_date:
        return {
            "verification_id": f"ver_{report_id}",
            "report_id": report_id,
            "check_id": CHECK_ID,
            "sources": [source],
            "result": "verified",
            "official_status": "agrees",
            "explanation": f"OATH agrees: hearing date is {official_date.isoformat()} (unofficial summary of public records).",
            "ran_at": ran_at,
        }

    return {
        "verification_id": f"ver_{report_id}",
        "report_id": report_id,
        "check_id": CHECK_ID,
        "sources": [source],
        "result": "contradicted",
        "official_status": "disagrees",
        "explanation": (
            f"OATH lists hearing date {official_date.isoformat()}, "
            f"which differs from the claimed date {claimed_date.isoformat()}."
        ),
        "ran_at": ran_at,
    }
