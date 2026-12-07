"""Shared data shapes for the deadlines module.

Matches plan/SHARED.md §6 using only the Python standard library.
Once the owner adds foundation/schemas.py, we can import directly from there.
"""
from typing import Any, Literal, TypedDict

ReportState = Literal[
    "submitted",
    "checking",
    "verified",
    "contradicted",
    "unverifiable",
    "expired",
    "flagged",
]

ActionTier = Literal["R", "L", "A", "D", "H", "S"]
ActionStatus = Literal[
    "proposed",
    "approved",
    "executed",
    "rejected",
    "undone",
    "expired",
    "failed",
]


class Verification(TypedDict, total=False):
    verification_id: str
    report_id: str
    check_id: str
    sources: list[dict[str, Any]]
    result: Literal["verified", "contradicted", "unverifiable"]
    official_status: Literal["agrees", "disagrees", "silent"]
    score: dict[str, Any]
    explanation: str
    sandbox_run_id: str
    fixture_id: str | None
    ran_at: str


class Deadline(TypedDict, total=False):
    deadline_id: str
    user_id: str
    key_type: str
    key_hash: str
    kind: str
    due_on: str
    opens_on: str | None
    place_id: str | None
    source_fact: dict[str, Any]
    cite: dict[str, Any]
    confidence: Literal["high", "possible"]
    status: Literal["upcoming", "due", "passed", "met"]
    playbook_id: str
    run_id: str


class Action(TypedDict, total=False):
    action_id: str
    plan_hash: str
    user_id: str
    goal_id: str | None
    plan_id: str | None
    tier: ActionTier
    type: str
    payload: dict[str, Any]
    preview: str
    status: ActionStatus
    approved_at: str | None
    ttl: str
    receipt: dict[str, Any] | None
    undo_of: str | None
    thread_id: str | None
    decided_by: str | None
    grant_id: str | None
    undo_until: str | None
    proposed_by: Literal["module", "outside_ai"]


class Grant(TypedDict, total=False):
    grant_id: str
    user_id: str
    action_type: str
    tier: Literal["A", "S"]
    scope: dict[str, Any]
    limits: dict[str, Any]
    expires_at: str
    created_at: str
    created_via: Literal["web_app"]
    revoked_at: str | None
    paused_at: str | None
    uses: int
