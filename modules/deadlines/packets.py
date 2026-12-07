"""Cited PDF evidence packet builder (Track B).

Must-ship packet kinds:
- hearing_checklist (for Never Default)
- heat_log (for Home & Housing)

TODO (Track B):
- Render real PDFs inside an E2B sandbox (internet off, no keys) and upload to S3.
- Add wording/privacy lints (0 banned words, 0 third-party names, every date cited).
"""
from __future__ import annotations

from typing import Any

try:
    from .ledger import DEFAULT_LEDGER, InMemoryLedger
except ImportError:
    from ledger import DEFAULT_LEDGER, InMemoryLedger

SUPPORTED_KINDS = frozenset({"hearing_checklist", "heat_log"})


def render_packet(
    kind: str,
    facts_list: list[dict[str, Any]],
    *,
    user_id: str,
    lang: str = "en",
    goal_id: str | None = None,
    ledger: InMemoryLedger | None = None,
) -> dict[str, Any]:
    """Propose a tier-L local PDF packet built strictly from cited facts."""
    if kind not in SUPPORTED_KINDS:
        raise ValueError(f"Unsupported packet kind: {kind} (expected one of {sorted(SUPPORTED_KINDS)})")
    if not facts_list:
        raise ValueError("Cannot build a packet without at least one cited fact")

    target_ledger = ledger or DEFAULT_LEDGER
    return target_ledger.propose_action(
        user_id,
        type=f"packet.{kind}",
        tier="L",
        payload={"kind": kind, "lang": lang, "fact_count": len(facts_list)},
        preview=f"Build {kind} PDF ({len(facts_list)} cited facts). Unofficial summary of public records.",
        goal_id=goal_id,
    )
