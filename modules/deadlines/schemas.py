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


class Fact(TypedDict, total=False):
    kind: str
    place: Any
    value: Any
    source: str
    valid_from: str | None
    valid_to: str | None
    known_at: str | None
    fetched_at: str | None
    raw_hash: str | None


class Reply(TypedDict, total=False):
    answer: Any
    reason: str
    as_of: str | None
    evidence: list[Fact]
    status: Literal["ok", "unknown", "stale", "rate_limited"]


class Change(TypedDict, total=False):
    change_id: str
    source_id: str
    dataset_id: str
    row_key: str
    row_hash: str
    prev_hash: str | None
    change: Literal["new", "changed", "removed"]
    observed_at: str
    source_updated_at: str | None
    place_keys: list[dict[str, str]]
    fields: dict[str, Any]
    changed_fields: list[str]
    count: int
    url: str


class Subscription(TypedDict, total=False):
    sub_id: str
    owner: str
    goal_id: str | None
    plan_id: str | None
    key_type: str
    key_value: str
    sensitive: bool
    consent_at: str | None
    expires_at: str | None


class Playbook(TypedDict, total=False):
    id: str
    version: str
    owner_module: str
    triggers: list[dict[str, Any]]
    steps: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    cites: list[dict[str, Any]]
    stale_after_days: int
    rule_checked_by: str
    evals: str


class LayerSpec(TypedDict, total=False):
    id: str
    owner_team: Literal["enroute", "borough-buddy", "deadlines", "home-housing", "owner"]
    kind: Literal["extrusion", "pins", "polygon", "heat_by_floor", "route_line"]
    source_tool: str
    legend: str


class Card(TypedDict, total=False):
    card_id: str
    user_id: str
    kind: Literal["alert", "brief_item", "approval", "match", "replan", "done_for_you", "report"]
    title: str
    why_mine: str
    facts: list[dict[str, Any]]
    action_ids: list[str]
    priority: int
    created_at: str
    dedupe_key: str
    expires_at: str | None
    layers: list[LayerSpec]
    actions: list[Literal["confirm", "contradict", "unsure", "approve"]]


class Report(TypedDict, total=False):
    report_id: str
    kind: str
    subject_key: dict[str, str]
    claim: dict[str, Any]
    observed_at: str
    reported_at: str
    reporter: str
    channel: Literal["web", "mcp", "voice", "photo", "text", "replay"]
    media_hash: str | None
    parse_confidence: float
    region: Literal["nyc", "nb_test"]
    state: ReportState
    replayed: bool
    origin: Literal["replayed", "builder", "live"]
    confirmations: dict[str, int]
    expires_at: str
    created_at: str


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
