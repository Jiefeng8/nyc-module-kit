"""Module entry point loaded by the shared FastAPI host (plan/SHARED.md §5.2).

Keep top-level imports to the Python standard library and foundation/ only so
CI can import this file with no installed packages and no API keys.
"""
from __future__ import annotations

from typing import Any

try:
    from .ledger import DEFAULT_LEDGER
    from .packets import render_packet
    from .playbooks import deadlines_for, run_playbook
    from .verify_summons import verify_summons
except ImportError:
    from ledger import DEFAULT_LEDGER
    from packets import render_packet
    from playbooks import deadlines_for, run_playbook
    from verify_summons import verify_summons


# ---- Exposed tool functions (names fixed in plan/SHARED.md §7) ----

def propose_action(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return DEFAULT_LEDGER.propose_action(*args, **kwargs)


def list_pending_approvals(user_id: str) -> list[dict[str, Any]]:
    return DEFAULT_LEDGER.list_pending_approvals(user_id)


def decide(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Web app shell only; never exposed to models or MCP."""
    return DEFAULT_LEDGER.decide(*args, **kwargs)


def card_decide(action_id: str, choice: str, *, card_nonce: str) -> dict[str, Any]:
    """MCP App card-only stub (owner wires nonce verification)."""
    raise NotImplementedError("card_decide nonce verification will be wired with the owner's MCP App host")


def create_grant(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Web app shell only; never exposed to models or MCP."""
    return DEFAULT_LEDGER.create_grant(*args, **kwargs)


def list_grants(user_id: str) -> list[dict[str, Any]]:
    return DEFAULT_LEDGER.list_grants(user_id)


def revoke_grant(grant_id: str) -> dict[str, Any]:
    return DEFAULT_LEDGER.revoke_grant(grant_id)


def pause_autonomy(user_id: str, paused: bool) -> dict[str, Any]:
    return DEFAULT_LEDGER.pause_autonomy(user_id, paused)


def undo(action_id: str) -> dict[str, Any]:
    return DEFAULT_LEDGER.undo(action_id)


# ---- Event handlers (topics fixed in plan/SHARED.md §8) ----

def on_goal_match(payload: dict[str, Any]) -> None:
    """Handle a matched OATH row from Home & Housing's matcher (TODO)."""
    return None


def on_report_verified(payload: dict[str, Any]) -> None:
    """Start a ledger proposal when a summons report is verified (TODO)."""
    return None


def on_report_contradicted(payload: dict[str, Any]) -> None:
    """Surface a disagreement card when OATH disagrees with a report (TODO)."""
    return None


handlers = {
    "goal.match": on_goal_match,
    "report.verified": on_report_verified,
    "report.contradicted": on_report_contradicted,
}

# ---- Scheduled jobs ----

jobs = [
    {
        "name": "deadlines.expire_approvals",
        "every": "5m",
        "run": DEFAULT_LEDGER.expire_stale,
    }
]

# Optional FastAPI router and MCP App cards (populated when web/card UI is added)
router = None
cards: dict[str, dict[str, Any]] = {}

__all__ = [
    "router",
    "handlers",
    "jobs",
    "cards",
    "verify_summons",
    "run_playbook",
    "deadlines_for",
    "render_packet",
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
