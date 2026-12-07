"""Approval-gated offline PDF packets built from allowlisted facts."""

from __future__ import annotations

from datetime import date, datetime, timezone
from hashlib import sha256
import math
import re
from typing import Any

try:
    from .pdf_render import build_localized_pdf, build_pdf
    from . import pdf_locale
    from .cards_render import BANNED_PHRASES, UNOFFICIAL_NOTICE, mask_summons_number
    from .ledger import DEFAULT_LEDGER, SQLiteLedger
    from .playbooks import (COMPUTATION_CITE, FIRST_REQUEST_CITE, OATH_HEARINGS, OATH_MISSED_HEARING_CITE,
                            OATH_RESCHEDULE, _first_request_due, _ny_day, hearing_plan)
    from .verify_summons import MASKABLE_TICKET_PATTERN, MAX_SNAPSHOT_AGE, _lookup_ticket, _parse_instant, parse_sane_date
except ImportError:
    from pdf_render import build_localized_pdf, build_pdf
    import pdf_locale
    from cards_render import BANNED_PHRASES, UNOFFICIAL_NOTICE, mask_summons_number
    from ledger import DEFAULT_LEDGER, SQLiteLedger
    from playbooks import (COMPUTATION_CITE, FIRST_REQUEST_CITE, OATH_HEARINGS, OATH_MISSED_HEARING_CITE,
                           OATH_RESCHEDULE, _first_request_due, _ny_day, hearing_plan)
    from verify_summons import MASKABLE_TICKET_PATTERN, MAX_SNAPSHOT_AGE, _lookup_ticket, _parse_instant, parse_sane_date

UNKNOWN = "UNKNOWN"
TITLES = {"hearing_checklist": "Hearing checklist", "heat_log": "Heat log"}
SUPPORTED_KINDS = frozenset(TITLES)
OATH_SOURCE = "jz4z-kudi"
HPD_SOURCE = "ygpa-z7cr"
USER_SOURCE = "user_reading"
NOTICE_SOURCE = "user_default_notice"
HPD_GUIDANCE = "https://www.nyc.gov/site/hpd/services-and-information/heat-and-hot-water-information.page"
SOURCES = {
    OATH_SOURCE: "NYC Open Data / OATH Hearings Division Case Status (jz4z-kudi)",
    HPD_SOURCE: "NYC Open Data / HPD complaints and problems (ygpa-z7cr)",
    "KNYC": "National Weather Service / KNYC station",
    "NWS": "National Weather Service",
    USER_SOURCE: "User-reported temperature log (unverified measurements)",
    NOTICE_SOURCE: "User-provided OATH default notice",
}
HEARING_FIELDS = {
    "hearing_on": ("Hearing date", ("hearing_on", "hearing_date")),
    "prep_by": ("Prepare by", ("prep_by", "prepare_by")),
    "notice_on": ("Default notice mailed or hand-delivered", ("notice_on", "default_notice_delivered_on")),
    "request_by": ("First-request deadline", ("request_by",)),
    "summons_masked": ("Summons", ("summons_masked", "summons_number", "ticket_number")),
}
HEAT_FIELDS = {
    "observed_at": ("Observed at", ("observed_at", "measured_at", "date")),
    "indoor_f": ("Indoor reading (F)", ("indoor_f", "indoor_temperature_f", "temperature_f")),
    "outdoor_f": ("Outdoor reading (F)", ("outdoor_f", "outdoor_temperature_f", "temperature_f")),
    "complaint_count": ("HPD heat complaints", ("complaint_count", "heat_complaint_count")),
}
HEAT_FIELDS_BY_SOURCE = {
    USER_SOURCE: ("observed_at", "indoor_f"),
    "NWS": ("observed_at", "outdoor_f"),
    "KNYC": ("observed_at", "outdoor_f"),
    HPD_SOURCE: ("observed_at", "complaint_count"),
}
MAX_FACTS = 100


def _date_text(value: Any, reference: date) -> str:
    if _parse_instant(value) is not None:
        value = value[:10]
    day = parse_sane_date(value, today=reference)
    return day.isoformat() if day is not None else UNKNOWN


def _timestamp(value: Any) -> str:
    instant = _parse_instant(value)
    return instant.isoformat().replace("+00:00", "Z") if instant is not None else UNKNOWN


def _summons(value: Any) -> str:
    if isinstance(value, str):
        stripped = value.strip()
        ticket = _lookup_ticket(stripped)
        if MASKABLE_TICKET_PATTERN.fullmatch(ticket):
            return mask_summons_number(ticket)
        if re.fullmatch(r"\*{4,6}[0-9]{3}[0-9A-Za-z]", stripped):
            return stripped
    return UNKNOWN


def _reading(value: Any) -> float | int | str:
    if type(value) in (float, int) and -150 <= value <= 250 and math.isfinite(value):
        return value
    return UNKNOWN


def _check_date_claim(values, keys, computed, reference):
    if computed == UNKNOWN:
        return
    if any(_date_text(values[key], reference) != computed for key in keys if values.get(key) not in (None, UNKNOWN)):
        raise ValueError("Packet contains contradictory deadline evidence.")


def _project_facts(kind: str, facts: list[dict[str, Any]], user_id: str, *, stored=False, holiday_calendar=None):
    if not isinstance(facts, list) or not 1 <= len(facts) <= MAX_FACTS:
        raise ValueError(f"A packet requires 1 to {MAX_FACTS} facts.")
    projected = []
    for fact in facts:
        if not isinstance(fact, dict):
            raise ValueError("Packet facts must be objects.")
        if not stored and isinstance(fact.get("source_fact"), dict):
            if fact.get("user_id") != user_id:
                continue
            deadline = fact
            fact = deadline["source_fact"]
            source_values = fact.get("value")
            fact = {
                **fact,
                "value": {
                    **(source_values if isinstance(source_values, dict) else {}),
                    **{key: deadline.get(key) for key in ("kind", "due_on")},
                },
            }
        source = fact.get("source")
        if not stored and source == f"user:{user_id}":
            source = NOTICE_SOURCE if kind == "hearing_checklist" and fact.get("kind") == "oath_default_notice" else USER_SOURCE
        elif not stored and source in (USER_SOURCE, NOTICE_SOURCE):
            source = None
        if not isinstance(source, str):
            continue
        if kind == "hearing_checklist":
            if source not in (OATH_SOURCE, NOTICE_SOURCE):
                continue
            fields = HEARING_FIELDS
            selected = ("notice_on", "request_by") if source == NOTICE_SOURCE else HEARING_FIELDS
        else:
            if source not in HEAT_FIELDS_BY_SOURCE:
                continue
            fields = HEAT_FIELDS
            selected = HEAT_FIELDS_BY_SOURCE[source]

        fetched_at = _timestamp(fact.get("fetched_at") or fact.get("as_of"))
        instant = _parse_instant(fetched_at)
        reference = _ny_day(instant) if instant is not None else None
        raw = fact.get("value")
        values = raw if isinstance(raw, dict) else {}
        clean = {}
        for name in selected:
            _, aliases = fields[name]
            value = next((values[key] for key in aliases if key in values), None)
            if reference is None:
                clean[name] = UNKNOWN
            elif name == "summons_masked":
                clean[name] = _summons(value)
            elif name in ("indoor_f", "outdoor_f"):
                clean[name] = _reading(value)
            elif name == "complaint_count":
                clean[name] = value if type(value) is int and 0 <= value <= 1_000_000 else UNKNOWN
            elif name == "observed_at":
                stamp = _timestamp(value)
                observed_day = _date_text(value if stamp == UNKNOWN else stamp, reference)
                clean[name] = stamp if observed_day != UNKNOWN and stamp != UNKNOWN else observed_day
            else:
                clean[name] = _date_text(value, reference)
        if kind == "hearing_checklist" and not stored and reference is not None:
            if source == OATH_SOURCE:
                hearing = clean["hearing_on"]
                _check_date_claim(values, HEARING_FIELDS["hearing_on"][1], hearing, reference)
                clean["prep_by"] = hearing_plan(hearing, today=reference)["prep_by"]
                _check_date_claim(values, ("prep_by", "prepare_by", "due_on"), clean["prep_by"], reference)
                clean["notice_on"] = clean["request_by"] = UNKNOWN
            else:
                notice = clean["notice_on"]
                missed = _date_text(values.get("missed_hearing_on"), reference)
                _check_date_claim(values, HEARING_FIELDS["notice_on"][1], notice, reference)
                if notice != UNKNOWN and (notice > reference.isoformat() or (missed != UNKNOWN and missed > notice)):
                    raise ValueError("Packet contains contradictory notice evidence.")
                result = None
                if notice != UNKNOWN and missed != UNKNOWN and values.get("first_request_eligibility") in (None, UNKNOWN, "first_request_confirmed"):
                    result = _first_request_due(date.fromisoformat(notice), holiday_calendar)
                clean["request_by"] = result.isoformat() if result is not None else UNKNOWN
                _check_date_claim(values, ("request_by", "due_on"), clean["request_by"], reference)
        projected.append({
            "source": source,
            "fetched_at": fetched_at,
            "value": clean,
            "replayed": fact.get("replayed") is True,
        })
    if not projected:
        raise ValueError("No supported source was supplied for this packet.")
    if kind == "hearing_checklist":
        for field in HEARING_FIELDS:
            known = {fact["value"][field] for fact in projected if fact["value"].get(field, UNKNOWN) != UNKNOWN}
            if len(known) > 1:
                raise ValueError("Packet contains contradictory hearing evidence.")
    return projected


def _packet_lines(kind: str, facts: list[dict[str, Any]], lang: str = "en") -> list[str]:
    def t(text):
        return pdf_locale.translate(text, lang)

    if kind == "hearing_checklist":
        lines = [
            t("Confirm the hearing date and how to respond with OATH."),
            t("Gather your summons and supporting records. Use OATH's official instructions."),
            f"{t('Official hearing guidance')}: {OATH_HEARINGS}",
            f"{t('Rescheduling')}: {OATH_RESCHEDULE}",
            f"{t('Missed hearings')}: {OATH_MISSED_HEARING_CITE['url']}",
            t("OATH decides whether to grant a new hearing. This checklist is not legal advice."),
        ]
        fields = HEARING_FIELDS
    else:
        lines = [
            t("Readings are recorded observations. HPD determines whether heat requirements were met."),
            t("Use the official agency instructions to seek help. This log is not a legal finding."),
            f"{t('Official heat and hot water guidance')}: {HPD_GUIDANCE}",
        ]
        fields = HEAT_FIELDS
    lines.append("")
    for index, fact in enumerate(facts, 1):
        heading = t(SOURCES[fact["source"]])
        if kind == "heat_log" and fact["source"] != USER_SOURCE:
            heading = f"{t('Independently sourced')}: {heading}"
        lines.append(f"[{index}] {heading}")
        timestamp = fact["fetched_at"] if fact["fetched_at"] != UNKNOWN else t(UNKNOWN)
        lines.append(f"{t('Source snapshot or retrieval time')}: {timestamp}")
        if fact["replayed"]:
            lines.append(t("Replayed data."))
        for name, value in fact["value"].items():
            lines.append(f"{t(fields[name][0])}: {t(UNKNOWN) if value == UNKNOWN else value} [{index}]")
        if fact["value"].get("prep_by", UNKNOWN) != UNKNOWN:
            lines.append(t("The prepare-by date is a planning recommendation."))
        if fact["value"].get("request_by", UNKNOWN) != UNKNOWN:
            lines.append(t("This date applies only if this is your first request."))
            lines.append(f"{t('First-request rule')}: {FIRST_REQUEST_CITE['url']}")
            lines.extend((f"{t('Time computation rule')}:", COMPUTATION_CITE["url"]))
        lines.append("")
    if any(phrase in "\n".join(lines).lower() for phrase in BANNED_PHRASES):
        raise ValueError("Packet wording failed validation.")
    return lines


def _pdf_document(title: str, lines: list[str]) -> bytes:
    return build_pdf(title, lines, UNOFFICIAL_NOTICE)


def _localized_recipe(kind, facts, lang):
    lines = [pdf_locale.translate(TITLES[kind], lang), pdf_locale.translate(UNOFFICIAL_NOTICE, lang),
             pdf_locale.REVIEW[lang], "", *_packet_lines(kind, facts, lang)]
    return {"lines": lines, "glyphs": pdf_locale.glyphs_for(lines, lang), "lang": lang}


def _packet_pdf(kind, facts, lang):
    if lang == "en":
        return _pdf_document(TITLES[kind], _packet_lines(kind, facts))
    return build_localized_pdf(**_localized_recipe(kind, facts, lang))


def render_packet(
    kind: str,
    facts_list: list[dict[str, Any]],
    *,
    user_id: str,
    lang: str = "en",
    goal_id: str | None = None,
    ledger: SQLiteLedger | None = None,
    resolve_hearing_evidence=None,
    resolve_heat_evidence=None,
) -> dict[str, Any]:
    """Propose a packet using only server-resolved authorized evidence.

    Resolvers receive (authenticated_user_id, requested_facts). The hearing
    resolver returns facts and a reviewed holiday calendar or None for the
    calendar. The heat resolver returns facts after verifying ownership,
    consent and source. Request facts serve only as lookup hints.
    """
    if not isinstance(kind, str) or kind not in SUPPORTED_KINDS:
        raise ValueError("Unsupported packet kind.")
    if lang not in pdf_locale.LANGUAGES:
        raise ValueError("Unsupported packet language.")
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("A packet requires a user.")
    if not isinstance(facts_list, list) or not 1 <= len(facts_list) <= MAX_FACTS or not all(
        isinstance(fact, dict) for fact in facts_list
    ):
        raise ValueError("A packet requires 1 to 100 fact objects.")
    calendar = None
    if kind == "hearing_checklist":
        if resolve_hearing_evidence is None:
            facts_list = [{"source": OATH_SOURCE}]
        else:
            facts_list, calendar = resolve_hearing_evidence(user_id, facts_list)
            if facts_list == []:
                facts_list = [{"source": OATH_SOURCE}]
    else:
        facts_list = _resolve_heat_evidence(resolve_heat_evidence, user_id, facts_list)
    facts = _project_facts(kind, facts_list, user_id, holiday_calendar=calendar)
    pdf_hash = sha256(_packet_pdf(kind, facts, lang)).hexdigest()
    preview = f"Build {TITLES[kind]} PDF ({len(facts)} cited facts). {UNOFFICIAL_NOTICE}."
    if lang != "en":
        preview += f" Language: {lang}. Draft translation; legal wording requires review."
    target_ledger = ledger if ledger is not None else DEFAULT_LEDGER
    return target_ledger.propose_action(
        user_id,
        type=f"packet.{kind}",
        tier="L",
        payload={
            "kind": kind,
            "lang": lang,
            "fact_count": len(facts),
            "filename": f"{kind}.pdf",
            "format": "pdf",
            "facts": facts,
            "pdf_sha256": pdf_hash,
        },
        preview=preview,
        plan_id=f"packet-v2:{pdf_hash}",
        goal_id=goal_id,
    )


def _resolve_heat_evidence(resolver, user_id, requested):
    if not callable(resolver):
        raise PermissionError("Heat logs require trusted, authorized evidence resolution.")
    facts = resolver(user_id, requested)
    if facts is None or facts == []:
        raise PermissionError("No authorized heat-log evidence was resolved.")
    return facts


def approved_packet_pdf(action_id: str, *, user_id: str, ledger: SQLiteLedger | None = None,
                        resolve_heat_evidence=None, resolve_hearing_evidence=None, now=None,
                        render_in_sandbox=None) -> bytes:
    """Return an executed packet after rechecking authorization and evidence.

    The host resolves the stored projections as lookup hints. Never use the
    approval payload itself as authoritative evidence.
    A host-supplied sandbox renderer runs after approval and revalidation;
    its bytes must match the approved digest. Sandbox errors propagate.
    """
    target_ledger = ledger if ledger is not None else DEFAULT_LEDGER
    action = target_ledger.get_action(action_id)
    if (
        action is None or action["user_id"] != user_id
        or action["tier"] != "L" or action["status"] != "executed"
        or (action.get("receipt") or {}).get("ok") is not True
    ):
        raise PermissionError("Packet delivery requires an approved action owned by the requester.")
    payload = action["payload"]
    kind = payload.get("kind")
    lang = payload.get("lang")
    if (
        not isinstance(kind, str) or kind not in SUPPORTED_KINDS
        or action["type"] != f"packet.{kind}" or lang not in pdf_locale.LANGUAGES
    ):
        raise ValueError("The approved action is not a supported PDF packet.")
    facts = _project_facts(kind, payload.get("facts"), user_id, stored=True)
    pdf = _packet_pdf(kind, facts, lang)
    digest = sha256(pdf).hexdigest()
    if digest != payload.get("pdf_sha256") or action.get("plan_id") != f"packet-v2:{digest}":
        raise ValueError("Packet contents changed. Preview and approve a new packet.")
    _revalidate_packet_evidence(kind, facts, user_id, resolve_heat_evidence, resolve_hearing_evidence, now)
    if render_in_sandbox is not None:
        rendered = render_in_sandbox(kind, facts) if lang == "en" else render_in_sandbox(kind, facts, lang=lang)
        if not isinstance(rendered, bytes) or rendered != pdf:
            raise ValueError("Sandbox PDF did not match the approved packet.")
        # A separate sandbox call can outlive authorization. Resolve again
        # immediately before returning bytes to the authenticated host.
        _revalidate_packet_evidence(kind, facts, user_id, resolve_heat_evidence, resolve_hearing_evidence, now)
        return rendered
    return pdf


def _revalidate_packet_evidence(kind, facts, user_id, resolve_heat_evidence, resolve_hearing_evidence, now):
    if kind == "heat_log":
        resolved = _resolve_heat_evidence(resolve_heat_evidence, user_id, facts)
        if _project_facts(kind, resolved, user_id) != facts:
            raise PermissionError("The approved heat-log evidence is no longer authorized or does not match.")
    else:
        if not callable(resolve_hearing_evidence):
            raise PermissionError("Hearing checklist delivery requires trusted evidence revalidation.")
        resolved, calendar = resolve_hearing_evidence(user_id, facts)
        if resolved is None:
            raise PermissionError("The approved hearing evidence is no longer authorized.")
        current = _project_facts(kind, resolved or [{"source": OATH_SOURCE}], user_id, holiday_calendar=calendar)
        if current != facts:
            raise PermissionError("The approved hearing evidence changed. Preview and approve a new packet.")
        clock = _parse_instant(now) if now is not None else datetime.now(timezone.utc)
        if clock is None:
            raise PermissionError("Hearing checklist delivery requires a valid clock.")
        for fact in current:
            if fact["source"] == OATH_SOURCE and any(value != UNKNOWN for value in fact["value"].values()):
                observed = _parse_instant(fact["fetched_at"])
                if observed is None or observed > clock or clock - observed > MAX_SNAPSHOT_AGE:
                    raise PermissionError("The approved OATH snapshot is stale or invalid.")
