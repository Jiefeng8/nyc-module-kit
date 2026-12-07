"""Plain-code deadline rules and playbook runner (Track B).

Rule: dates and windows NEVER come from an LLM. Every date rule here must be
plain Python backed by a cited city rule and table tests.

TODO (Track B):
- Finalize playbook format (YAML + Python or pure Python) and answer design question #2.
- Implement full oath-never-default and oath-missed-hearing playbooks.
- Store deadlines in SQLite locally (DynamoDB on AWS) and emit deadline.due events.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from foundation import facts  # noqa: E402

try:
    from .verify_summons import parse_sane_date
except ImportError:
    from verify_summons import parse_sane_date

OATH_MISSED_HEARING_CITE = {
    "rule": "Request a new hearing within 75 days of a missed hearing date, once per summons (48 RCNY 6-21(e))",
    "url": "https://www.nyc.gov/site/oath/hearings/missed-hearings-default-frequently-asked-questions.page",
    "checked_on": "2026-12-04",
}


def hearing_plan(hearing_date_str: str | None, *, prep_days_before: int = 7) -> dict[str, Any]:
    """Compute prepare-by date and 75-day missed-hearing window in plain code."""
    hearing_on = parse_sane_date(hearing_date_str)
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


def run_playbook(
    playbook_id: str,
    trigger: dict[str, Any],
    *,
    user_id: str,
    goal_id: str | None = None,
    now: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Stub playbook runner returning the shared Reply shape."""
    if playbook_id not in ("oath-never-default", "oath-missed-hearing"):
        return facts.reply(None, f"Unknown playbook: {playbook_id}", [], as_of=now)

    plan = hearing_plan(trigger.get("hearing_date"))
    if plan["hearing_on"] == facts.UNKNOWN:
        return facts.reply(None, "Missing or invalid hearing date", [], as_of=now)

    evidence = [
        {
            "kind": "oath_hearing",
            "place": {"bbl": trigger.get("bbl")},
            "value": plan,
            "source": "jz4z-kudi",
            "fetched_at": now or "",
        }
    ]
    return facts.reply(
        {
            "run_id": f"run_{playbook_id}",
            "deadlines": [plan],
            "action_ids": [],
            "status": "dry_run" if dry_run else "ok",
        },
        "Unofficial summary of public records; OATH decides.",
        evidence,
        as_of=now,
    )


def deadlines_for(
    user_id: str,
    *,
    keys: list[str] | None = None,
    horizon_days: int = 90,
    now: str | None = None,
) -> dict[str, Any]:
    """Stub query for a user's upcoming deadlines (returns UNKNOWN until storage is wired)."""
    return facts.reply(None, "No stored deadlines yet (stub)", [], as_of=now)
