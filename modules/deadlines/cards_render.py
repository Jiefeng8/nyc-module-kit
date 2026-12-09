"""Stdlib-only card rendering, redaction, freshness, and text fallback helpers (Track A)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
from typing import Any

STRICT_CSP = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';"
UNOFFICIAL_NOTICE = "Unofficial summary of public records"
MISSED_HEARING_NOTICE = (
    "If you are the respondent, you may be able to ask for a new hearing within 75 days "
    "of the mailing or hand delivery of the default decision. OATH decides."
)

BANNED_PHRASES: tuple[str, ...] = (
    "you are eligible",
    "legal to park",
    "guaranteed safe",
    "we filed",
    "we paid",
    "100% legal",
)

DROP_NAME_FIELDS: frozenset[str] = frozenset(
    {
        "respondent_last_name",
        "respondent_name",
        "applicant_name",
        "legalname",
    }
)

_SENSITIVE_META_KEYS = frozenset({"_meta", "card_nonces", "card_nonce"})


def mask_summons_number(raw: str | None) -> str:
    """Mask all but the last 4 characters of a summons number, or return UNKNOWN."""
    if raw is None:
        return "UNKNOWN"
    s = str(raw).strip()
    if not s:
        return "UNKNOWN"
    if len(s) <= 4:
        return "*" * len(s)
    return ("*" * (len(s) - 4)) + s[-4:]


def redact_third_party_names(obj: Any) -> Any:
    """Recursively strip third-party name fields from nested dicts and lists."""
    if isinstance(obj, dict):
        return {
            k: redact_third_party_names(v)
            for k, v in obj.items()
            if str(k).strip().lower() not in DROP_NAME_FIELDS
        }
    if isinstance(obj, list):
        return [redact_third_party_names(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_third_party_names(item) for item in obj)
    return obj


def _sanitize_for_card(obj: Any) -> Any:
    """Redact third-party names, drop card nonces/_meta, and mask summons numbers."""
    cleaned = redact_third_party_names(obj)
    return _mask_card_fields(cleaned)


def _mask_card_fields(obj: Any) -> Any:
    if isinstance(obj, dict):
        key_type = str(obj.get("key_type", "")).strip().lower()
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in _SENSITIVE_META_KEYS:
                continue
            if kl in ("summons_number", "ticket_number"):
                out[k] = mask_summons_number(None if v is None else str(v))
            elif kl == "key_value" and key_type in ("summons", "summons_number"):
                out[k] = mask_summons_number(None if v is None else str(v))
            else:
                out[k] = _mask_card_fields(v)
        return out
    if isinstance(obj, list):
        return [_mask_card_fields(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_mask_card_fields(item) for item in obj)
    return obj


def lint_card_text(text: str) -> list[str]:
    """Return a list of wording rule violations found in card text."""
    lower = (text or "").lower()
    return [f"Banned phrase: {phrase}" for phrase in BANNED_PHRASES if phrase in lower]


def is_oath_stale(
    as_of: str | None,
    *,
    now: datetime | None = None,
    max_age_hours: int = 48,
) -> bool:
    """Return True if an OATH timestamp is missing, invalid, or older than max_age_hours."""
    if not as_of or not isinstance(as_of, str):
        return True
    raw = as_of.strip()
    if not raw or raw.upper() == "UNKNOWN":
        return True
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return (ref - parsed) > timedelta(hours=max_age_hours)


def _is_level1_action(action: dict[str, Any]) -> bool:
    tier = str(action.get("tier", "")).strip().upper()
    payload = action.get("payload") if isinstance(action.get("payload"), dict) else {}
    existing_group = action.get("existing_group") is True or payload.get("existing_group") is True
    if tier == "A":
        return True
    if tier == "S" and existing_group:
        return True
    return False


def _is_done_for_you(action: dict[str, Any]) -> bool:
    if action.get("kind") == "done_for_you" or action.get("done_for_you") is True:
        return True
    return str(action.get("status", "")).strip().lower() == "executed"


def _normalize_actions_input(
    actions: list[dict[str, Any]] | dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if actions is None:
        return []
    if isinstance(actions, dict):
        if isinstance(actions.get("actions"), list):
            raw_list = actions["actions"]
        else:
            raw_list = [actions]
    elif isinstance(actions, list):
        raw_list = actions
    else:
        return []
    return [
        _sanitize_for_card(dict(item))
        for item in raw_list
        if isinstance(item, dict)
    ]


def _extract_summons_from_dict(item: dict[str, Any]) -> str | None:
    for key in ("summons_masked", "summons_number", "ticket_number"):
        val = item.get(key)
        if val is not None and str(val).strip():
            return mask_summons_number(str(val)) if key != "summons_masked" else str(val)
    for nested_key in ("payload", "source_fact", "claim", "subject_key"):
        nested = item.get(nested_key)
        if isinstance(nested, dict):
            if nested_key == "subject_key" and nested.get("type") in ("summons", "summons_number"):
                val = nested.get("value")
                if val is not None and str(val).strip():
                    return mask_summons_number(str(val))
            found = _extract_summons_from_dict(nested)
            if found is not None:
                return found
    return None


def _format_material_fact_lines(action: dict[str, Any], *, max_facts: int = 10) -> list[str]:
    """Format sanitized material facts from action payload (such as PDF packet facts)."""
    payload = action.get("payload")
    if not isinstance(payload, dict):
        return []
    raw_facts = payload.get("facts")
    if not isinstance(raw_facts, list) or not raw_facts:
        return []
    lines: list[str] = []
    valid_facts = [f for f in raw_facts if isinstance(f, dict)]
    for idx, fact in enumerate(valid_facts[:max_facts], start=1):
        source = str(fact.get("source") or "UNKNOWN")
        details: list[str] = []
        val = fact.get("value")
        if isinstance(val, dict):
            for k in sorted(val.keys()):
                v = val[k]
                if v is None or v == "" or isinstance(v, (dict, list)):
                    continue
                details.append(f"{k}: {v}")
        elif val is not None and val != "":
            details.append(f"value: {val}")
        fetched_at = fact.get("fetched_at")
        if isinstance(fetched_at, str) and fetched_at.strip():
            details.append(f"as of {fetched_at.strip()}")
        detail_str = f" — {', '.join(details)}" if details else ""
        lines.append(f"[{idx}] {source}{detail_str}")
    if len(valid_facts) > max_facts:
        lines.append(f"(+{len(valid_facts) - max_facts} more cited facts)")
    pdf_sha = payload.get("pdf_sha256")
    if isinstance(pdf_sha, str) and pdf_sha.strip():
        lines.append(f"PDF SHA-256: {pdf_sha.strip()[:16]}")
    return lines


def approval_text_fallback(
    actions: list[dict[str, Any]] | dict[str, Any] | None,
    *,
    as_of: str | None = None,
    web_base_url: str = "/deadlines/approvals",
) -> str:
    """Render plain-text fallback for pending approval and Done-for-you cards without leaking nonces."""
    items = _normalize_actions_input(actions)
    freshness = as_of.strip() if isinstance(as_of, str) and as_of.strip() else "UNKNOWN"
    lines: list[str] = [
        UNOFFICIAL_NOTICE,
        f"Data as of: {freshness}",
    ]
    if not items:
        lines.append("No pending approvals.")
        lines.append(f"Manage approvals in web app: {web_base_url}")
        return "\n".join(lines)

    for idx, action in enumerate(items, start=1):
        action_id = str(action.get("action_id") or f"item-{idx}")
        tier = str(action.get("tier") or "UNKNOWN").upper()
        status = str(action.get("status") or "proposed")
        preview = str(action.get("preview") or "(no preview)")
        masked_summons = _extract_summons_from_dict(action)
        summons_part = f" | Summons: {masked_summons}" if masked_summons else ""
        lines.append(f"[{idx}] {preview} (Tier {tier}, status: {status}, id: {action_id}{summons_part})")
        fact_lines = _format_material_fact_lines(action)
        if fact_lines:
            lines.append("    Material facts:")
            for fl in fact_lines:
                lines.append(f"      - {fl}")
        if _is_done_for_you(action):
            lines.append("    Done for you. Options: Undo | Pause these")
        else:
            options = ["Approve", "Reject", f"Edit ({web_base_url})"]
            if _is_level1_action(action):
                options.append(f"Allow this kind from now on ({web_base_url})")
            lines.append("    Options: " + " | ".join(options))

    lines.append(f"Open web app: {web_base_url}")
    return "\n".join(lines)


def _normalize_deadlines_input(
    deadlines: list[dict[str, Any]] | dict[str, Any] | None,
    *,
    as_of: str | None = None,
    replayed: bool = False,
) -> tuple[list[dict[str, Any]], str | None, bool]:
    effective_as_of = as_of
    effective_replayed = bool(replayed)

    if isinstance(deadlines, dict):
        if not effective_as_of and isinstance(deadlines.get("as_of"), str):
            effective_as_of = deadlines["as_of"]
        if deadlines.get("replayed") is True:
            effective_replayed = True
        if "answer" in deadlines:
            ans = deadlines["answer"]
            if ans is None:
                raw_items: list[Any] = []
            elif isinstance(ans, list):
                raw_items = ans
            elif isinstance(ans, dict) and isinstance(ans.get("deadlines"), list):
                raw_items = ans["deadlines"]
            elif isinstance(ans, dict):
                raw_items = [ans]
            else:
                raw_items = []
        elif isinstance(deadlines.get("deadlines"), list):
            raw_items = deadlines["deadlines"]
        else:
            raw_items = [deadlines]
    elif isinstance(deadlines, list):
        raw_items = deadlines
    else:
        raw_items = []

    items: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        if raw.get("replayed") is True:
            effective_replayed = True
        items.append(_sanitize_for_card(dict(raw)))

    return items, effective_as_of, effective_replayed


def hearing_text_fallback(
    deadlines: list[dict[str, Any]] | dict[str, Any] | None,
    *,
    as_of: str | None = None,
    now: datetime | None = None,
    replayed: bool = False,
    web_base_url: str = "/deadlines/hearings",
) -> str:
    """Render plain-text fallback for OATH hearing deadline cards."""
    items, effective_as_of, effective_replayed = _normalize_deadlines_input(
        deadlines, as_of=as_of, replayed=replayed
    )
    freshness = (
        effective_as_of.strip()
        if isinstance(effective_as_of, str) and effective_as_of.strip()
        else "UNKNOWN"
    )
    stale = is_oath_stale(effective_as_of, now=now)

    lines: list[str] = [
        UNOFFICIAL_NOTICE,
        f"Source: OATH Hearings Division (jz4z-kudi) as of {freshness}",
    ]
    if effective_replayed:
        lines.append("Badge: replayed")
    if stale:
        lines.append("Warning: OATH data may be stale (older than 48 hours or missing timestamp).")

    if not items:
        lines.append("Hearing date: UNKNOWN | Prepare by: UNKNOWN")
    else:
        for idx, item in enumerate(items, start=1):
            hearing_date = str(item.get("hearing_on") or item.get("due_on") or "").strip() or "UNKNOWN"
            prep_by = str(item.get("prep_by") or "").strip() or "UNKNOWN"
            summons = _extract_summons_from_dict(item)
            summons_str = f"Summons {summons} | " if summons else ""
            lines.append(f"[{idx}] {summons_str}Hearing date: {hearing_date} | Prepare by: {prep_by}")

    lines.append(MISSED_HEARING_NOTICE)
    lines.append(f"Actions: Add reminder | Get checklist | Web app: {web_base_url}")
    return "\n".join(lines)


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


_CARD_BASE_CSS = (
    "body{font-family:system-ui,-apple-system,sans-serif;margin:0;padding:16px;background:#f7f8fa;color:#111827;}"
    ".card{max-width:640px;margin:0 auto;background:#ffffff;border:1px solid #d1d5db;border-radius:10px;padding:16px;}"
    ".notice{font-size:12px;color:#4b5563;margin:0 0 8px 0;}"
    ".meta{font-size:12px;color:#374151;margin:0 0 12px 0;}"
    ".badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600;margin-right:6px;}"
    ".badge-replayed{background:#e0e7ff;color:#1e40af;}"
    ".badge-stale{background:#fef3c7;color:#92400e;}"
    ".badge-done{background:#dcfce7;color:#166534;}"
    ".warn{background:#fffbeb;border:1px solid #f59e0b;color:#92400e;padding:8px 10px;border-radius:6px;margin:8px 0;font-size:13px;}"
    ".item{border-top:1px solid #e5e7eb;padding:12px 0;}"
    ".actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px;}"
    ".btn{display:inline-block;padding:6px 12px;border-radius:6px;border:1px solid #d1d5db;background:#fff;color:#111827;font-size:13px;text-decoration:none;}"
    ".btn-primary{background:#1d4ed8;border-color:#1d4ed8;color:#fff;}"
    ".btn-danger{border-color:#dc2626;color:#b91c1c;}"
)


def render_approval_html(
    actions: list[dict[str, Any]] | dict[str, Any] | None,
    *,
    as_of: str | None = None,
    web_base_url: str = "/deadlines/approvals",
) -> str:
    """Render escaped, self-contained fallback HTML for approval and Done-for-you cards."""
    items = _normalize_actions_input(actions)
    freshness = as_of.strip() if isinstance(as_of, str) and as_of.strip() else "UNKNOWN"
    safe_url = _esc(web_base_url)

    body_parts: list[str] = [
        f'<p class="notice">{_esc(UNOFFICIAL_NOTICE)}</p>',
        f'<p class="meta">As of: {_esc(freshness)}</p>',
    ]

    if not items:
        body_parts.append("<p>No pending approvals.</p>")
    else:
        for action in items:
            action_id = str(action.get("action_id") or "")
            tier = str(action.get("tier") or "UNKNOWN").upper()
            status = str(action.get("status") or "proposed")
            preview = str(action.get("preview") or "(no preview)")
            masked_summons = _extract_summons_from_dict(action)
            summons_html = (
                f'<div class="meta">Summons: {_esc(masked_summons)}</div>'
                if masked_summons
                else ""
            )
            fact_lines = _format_material_fact_lines(action)
            if fact_lines:
                li_items = "".join(f"<li>{_esc(fl)}</li>" for fl in fact_lines)
                facts_html = f'<div class="meta"><strong>Material facts:</strong><ul>{li_items}</ul></div>'
            else:
                facts_html = ""

            if _is_done_for_you(action):
                badge = '<span class="badge badge-done">Done for you</span>'
                buttons = (
                    '<button type="button" class="btn">Undo</button>'
                    '<button type="button" class="btn">Pause these</button>'
                )
            else:
                badge = ""
                allow_btn = (
                    f'<a class="btn" href="{safe_url}?action_id={_esc(action_id)}&amp;grant=1">'
                    "Allow this kind from now on</a>"
                    if _is_level1_action(action)
                    else ""
                )
                buttons = (
                    '<button type="button" class="btn btn-primary">Approve</button>'
                    f'<a class="btn" href="{safe_url}?action_id={_esc(action_id)}&amp;mode=edit">Edit</a>'
                    '<button type="button" class="btn btn-danger">Reject</button>'
                    f"{allow_btn}"
                )

            body_parts.append(
                f'<div class="item">'
                f"{badge}<strong>{_esc(preview)}</strong>"
                f'<div class="meta">Tier {_esc(tier)} &middot; Status: {_esc(status)}</div>'
                f"{summons_html}"
                f"{facts_html}"
                f'<div class="actions">{buttons}</div>'
                f"</div>"
            )

    body_parts.append(f'<p class="meta"><a href="{safe_url}">Open web app</a></p>')
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{STRICT_CSP}">'
        f"<title>Deadlines Approvals</title><style>{_CARD_BASE_CSS}</style></head>"
        f'<body><main class="card">{"".join(body_parts)}</main></body></html>'
    )


def render_hearing_html(
    deadlines: list[dict[str, Any]] | dict[str, Any] | None,
    *,
    as_of: str | None = None,
    now: datetime | None = None,
    replayed: bool = False,
    web_base_url: str = "/deadlines/hearings",
) -> str:
    """Render escaped, self-contained fallback HTML for OATH hearing deadline cards."""
    items, effective_as_of, effective_replayed = _normalize_deadlines_input(
        deadlines, as_of=as_of, replayed=replayed
    )
    freshness = (
        effective_as_of.strip()
        if isinstance(effective_as_of, str) and effective_as_of.strip()
        else "UNKNOWN"
    )
    stale = is_oath_stale(effective_as_of, now=now)
    safe_url = _esc(web_base_url)

    badges: list[str] = []
    if effective_replayed:
        badges.append('<span class="badge badge-replayed">replayed</span>')
    if stale:
        badges.append('<span class="badge badge-stale">stale</span>')

    body_parts: list[str] = [
        f'<p class="notice">{_esc(UNOFFICIAL_NOTICE)}</p>',
        f'<p class="meta">{"".join(badges)}Source: OATH Hearings Division (jz4z-kudi) &middot; as of {_esc(freshness)}</p>',
    ]
    if stale:
        body_parts.append(
            '<div class="warn">OATH data may be stale (older than 48 hours or missing timestamp).</div>'
        )

    if not items:
        body_parts.append(
            '<div class="item">'
            "<div><strong>Hearing date:</strong> UNKNOWN</div>"
            "<div><strong>Prepare by:</strong> UNKNOWN</div>"
            "</div>"
        )
    else:
        for item in items:
            hearing_date = str(item.get("hearing_on") or item.get("due_on") or "").strip() or "UNKNOWN"
            prep_by = str(item.get("prep_by") or "").strip() or "UNKNOWN"
            summons = _extract_summons_from_dict(item)
            summons_html = (
                f"<div><strong>Summons:</strong> {_esc(summons)}</div>"
                if summons
                else ""
            )
            body_parts.append(
                f'<div class="item">'
                f"{summons_html}"
                f"<div><strong>Hearing date:</strong> {_esc(hearing_date)}</div>"
                f"<div><strong>Prepare by:</strong> {_esc(prep_by)}</div>"
                "</div>"
            )

    body_parts.append(f'<p class="notice">{_esc(MISSED_HEARING_NOTICE)}</p>')
    body_parts.append(
        '<div class="actions">'
        '<button type="button" class="btn btn-primary">Add reminder</button>'
        '<button type="button" class="btn">Get checklist</button>'
        f'<a class="btn" href="{safe_url}">Open web app</a>'
        "</div>"
    )

    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{STRICT_CSP}">'
        f"<title>OATH Hearing Countdown</title><style>{_CARD_BASE_CSS}</style></head>"
        f'<body><main class="card">{"".join(body_parts)}</main></body></html>'
    )
