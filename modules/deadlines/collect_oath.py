"""Opt-in collection of privacy-minimized official OATH fixtures.

Run from the repository root:
    python modules/deadlines/collect_oath.py

NYC_OPEN_DATA_APP_TOKEN is optional and sent as a request header.

This is a stratified convenience sample, not a random sample or a labelled
replay evaluation. No raw response, ticket number, or pseudonymization key is
written. Ticket aliases are stable only within one collection.

The separate operational API returns private, consent-scoped snapshots to a
trusted caller. The public fixture writer refuses that format.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import hmac
from http.client import HTTPException, IncompleteRead
import json
import os
from pathlib import Path
import re
import secrets
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    from .playbooks import _consented_bbls
    from .verify_summons import (BOROUGH_CODES, MAX_OATH_SNAPSHOT_ROWS, MAX_SNAPSHOT_AGE, OPERATIONAL_TICKET_SCHEME, PUBLIC_TICKET_SCHEME,
                                 PRIVATE_OPERATIONAL, _parse_instant, derive_bbl, parse_sane_date)
except ImportError:
    from playbooks import _consented_bbls
    from verify_summons import (BOROUGH_CODES, MAX_OATH_SNAPSHOT_ROWS, MAX_SNAPSHOT_AGE, OPERATIONAL_TICKET_SCHEME, PUBLIC_TICKET_SCHEME,
                                PRIVATE_OPERATIONAL, _parse_instant, derive_bbl, parse_sane_date)

DATASET = "jz4z-kudi"
HOST = "https://data.cityofnewyork.us"
API = f"{HOST}/resource/{DATASET}.json"
CATALOG = f"{HOST}/api/views/{DATASET}.json"
OUTPUT = Path(__file__).parent / "fixtures" / "oath_official_sample.json"
FIELDS = ("ticket_number", "hearing_date", "hearing_status", "hearing_result")
LOCATION_FIELDS = (
    "violation_location_borough", "violation_location_block_no", "violation_location_lot_no",
)
OPERATIONAL_FIELDS = (*FIELDS, *LOCATION_FIELDS)
PUBLIC_REPLAY = "public_replay"
MAX_WATCH_ROWS = 10_000
MAX_WATCH_LOTS = 100
MAX_WATCH_PAGE_SIZE = 200
MAX_WATCH_REQUESTS = 1_000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
PUBLIC_NOTE = "Sanitized real observations. Ticket values are per-snapshot aliases. This sample has no evaluation labels."
STRATA = {
    "issued_or_rescheduled": "hearing_status IN ('NEW ISSUANCE', 'RESCHEDULED')",
    "defaulted": "hearing_status = 'DEFAULTED'",
    "completed": "hearing_status = 'HEARING COMPLETED'",
    "missing_status": "hearing_status IS NULL",
}
PAGE_SIZE = 85
MIN_PAGE_SIZE = 20
PUBLIC_PAGE_ORDER = ":id"
MIN_ROWS = 200
# Reviewed publisher codes. Preserve exact variants, and count unfamiliar
# categories without persisting arbitrary strings that could contain PII.
KNOWN_STATUS = frozenset({
    "PAID IN FULL", "WRITTEN OFF", "HEARING COMPLETED", "DOCKETED", "DEFAULTED",
    "NEW ISSUANCE", "RESCHEDULED", "APPEAL DECIS RENDERD", "PAY BEFORE ISS",
    "ASSIGNED", "STAYED", "STIPULATION OFFERED", "HRG BEFORE ASSIGN",
    "ACCEPTED FOR APPEAL", "ASSIGNED TO APPEALS", "PERFECTION REQUIRED",
    "STIP NEEDS REVIEW", "STAY DENIED", "STAY REQUESTED", "ADJOURNED",
})
KNOWN_RESULT = frozenset({
    "IN VIOLATION", "WRITTEN OFF", "DEFAULTED", "DISMISSED", "DEFAULT",
    "SETTL IN-VIO", "SUSTAINED", "Sustained", "STIPULATED", "DEFAULT/NO APPEARNCE",
    "Default/ No Appearance", "POP IN-VIOL", "Dismissed Defective Service",
    "Dismissed No Violation/On the Merits", "ADMIT IN-VIO", "ADJOURNED",
    "REOPENED/DEFAULT/CON", "POP/IN-VIOL", "Dismissed - Wrong Party Named", "NONE",
})
CODES = {"hearing_status": KNOWN_STATUS, "hearing_result": KNOWN_RESULT}
TRANSIENT = {408, 429, 500, 502, 503, 504}
APP_TOKEN_ENV = "NYC_OPEN_DATA_APP_TOKEN"


def _fetch_json(url):
    token = os.environ.get(APP_TOKEN_ENV) if url.partition("?")[0] in (API, CATALOG) else None
    if token and not re.fullmatch(r"[!-~]+", token):
        raise ValueError("NYC Open Data application token has an invalid header format.")
    for attempt in range(2):
        try:
            request = Request(url, headers={"Accept": "application/json", "User-Agent": "nyc-module-kit"})
            if token:
                request.add_unredirected_header("X-App-Token", token)
            with urlopen(request, timeout=30) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ValueError("NYC Open Data response exceeded the byte limit.")
                return json.loads(body)
        except HTTPError as problem:
            retry_after = problem.headers.get("Retry-After") if problem.headers is not None else None
            try:
                problem.close()
            except (OSError, HTTPException):
                pass  # Preserve the bounded handling of the original HTTP status.
            delay = 2
            if retry_after is not None:
                # Only retry a short numeric delay. Check before converting so
                # a large or malformed untrusted header cannot escape handling.
                if retry_after.isascii() and retry_after.isdecimal():
                    digits = retry_after.lstrip("0") or "0"
                    delay = int(digits) if len(digits) == 1 else None
                else:
                    delay = None
            if attempt or problem.code not in TRANSIENT or delay is None or delay > 5:
                raise ValueError(f"NYC Open Data returned HTTP {problem.code}.") from None
            sleep(delay)
        except IncompleteRead:
            if attempt:
                raise ValueError("NYC Open Data returned an incomplete response.") from None
            sleep(2)
        except HTTPException:
            if attempt:
                raise ValueError("NYC Open Data returned an invalid HTTP response.") from None
            sleep(2)
        except OSError:
            if attempt:
                raise ValueError("NYC Open Data was unreachable or timed out.") from None
            sleep(2)
        except (UnicodeError, json.JSONDecodeError):
            raise ValueError("NYC Open Data did not return valid JSON.") from None


def _source_time(metadata, fetched_at):
    stamp = metadata.get("rowsUpdatedAt") if isinstance(metadata, dict) else None
    if type(stamp) is not int:
        raise ValueError("NYC Open Data did not provide a valid rowsUpdatedAt timestamp.")
    try:
        updated_at = datetime.fromtimestamp(stamp, timezone.utc)
    except (ValueError, OSError, OverflowError):
        raise ValueError("NYC Open Data returned an invalid snapshot timestamp.") from None
    if updated_at.year < 2000 or updated_at > fetched_at:
        raise ValueError("NYC Open Data returned a snapshot timestamp outside the usable range.")
    return updated_at


def _iso(instant):
    return instant.isoformat().replace("+00:00", "Z")


def _validate_key(key_secret):
    if not isinstance(key_secret, bytes) or len(key_secret) < 32:
        raise ValueError("Operational OATH collection requires a stable key of at least 32 bytes.")


def _valid_ticket(ticket):
    return isinstance(ticket, str) and re.fullmatch(r"[0-9]{9}[0-9A-Za-z]", ticket.strip()) is not None


def operational_ticket_alias(ticket: str, *, key_secret: bytes) -> str:
    """Convert a consented ticket in memory to the exact key used by the verifier."""
    _validate_key(key_secret)
    if not _valid_ticket(ticket):
        raise ValueError("Unsupported OATH ticket format.")
    message = OPERATIONAL_TICKET_SCHEME.encode("ascii") + b":" + ticket.strip().encode("ascii")
    return hmac.new(key_secret, message, hashlib.sha256).hexdigest()


def _sanitize(pages, as_of, secret, *, authorized_bbls=None):
    rows = {}
    spellings = {}
    quality = Counter()
    for page in pages:
        for raw in page:
            ticket = raw.get("ticket_number") if isinstance(raw, dict) else None
            if not _valid_ticket(ticket):
                quality["invalid_ticket_rows_skipped"] += 1
                continue
            ticket = ticket.strip()
            bbl = derive_bbl(raw) if authorized_bbls is not None else None
            if authorized_bbls is not None and bbl not in authorized_bbls:
                quality["unmatched_or_invalid_location_rows_skipped"] += 1
                continue
            if spellings.setdefault(ticket.upper(), ticket) != ticket:
                raise ValueError("OATH summons normalization collision requires review.")
            if authorized_bbls is None:
                alias = hmac.new(secret, ticket.encode("ascii"), hashlib.sha256).hexdigest()
                location = {}
            else:
                alias = operational_ticket_alias(ticket, key_secret=secret)
                # Keep only the canonical tax-lot components the offline verifier and runner already read.
                location = dict(zip(LOCATION_FIELDS, (raw[LOCATION_FIELDS[0]].strip().upper(), bbl[1:6], bbl[6:])))
            raw_date = raw.get("hearing_date")
            day = parse_sane_date(raw_date, today=as_of.date())
            if day is None:
                quality["missing_hearing_date" if raw_date in (None, "") else "invalid_hearing_date"] += 1
            row = {"ticket_number": alias, "hearing_date": day.isoformat() if day is not None else None, **location}
            for field, allowed in CODES.items():
                value = raw.get(field)
                if value in (None, ""):
                    row[field] = None
                elif isinstance(value, str) and value in allowed:
                    row[field] = value
                else:
                    quality[f"unreviewed_{field}_values_omitted"] += 1
                    row[field] = "UNKNOWN"
            variants = rows.setdefault(alias, [])
            if row in variants:
                quality["equivalent_duplicate_rows"] += 1
            else:
                variants.append(row)
    conflicting = sum(len(variants) > 1 for variants in rows.values())
    if authorized_bbls is None:
        quality["conflicting_tickets_excluded"] = conflicting
        return [variants[0] for _, variants in sorted(rows.items()) if len(variants) == 1], dict(quality)
    # Keep distinct sanitized conflicts so the runner can withhold an existing deadline.
    quality["conflicting_tickets_retained"] = conflicting
    return [row for _, variants in sorted(rows.items()) for row in variants], dict(quality)


def _inventory(metadata, rows):
    columns = {column["fieldName"]: column for column in metadata.get("columns", [])}
    inventory = {}
    for field, allowed in CODES.items():
        profile = columns.get(field, {}).get("cachedContents", {})
        cardinality = profile.get("cardinality")
        reviewed_top = sorted(
            entry["item"] for entry in profile.get("top", [])
            if isinstance(entry.get("item"), str) and entry["item"] in allowed
        )
        inventory[field] = {
            "sample_value_counts": dict(sorted(Counter(row[field] for row in rows if row[field] in allowed).items())),
            "sample_missing_or_omitted": sum(row[field] not in allowed for row in rows),
            "catalog_distinct_non_null_count": int(cardinality) if isinstance(cardinality, str) and cardinality.isdecimal() else None,
            "catalog_reviewed_top_values": reviewed_top,
        }
    return inventory


def collect(fetch=_fetch_json, *, page_size=PAGE_SIZE):
    if type(page_size) is not int or not MIN_PAGE_SIZE <= page_size <= PAGE_SIZE:
        raise ValueError(f"Page size must be between {MIN_PAGE_SIZE} and {PAGE_SIZE}.")
    metadata = fetch(CATALOG)
    started_at = datetime.now(timezone.utc)
    as_of = _source_time(metadata, started_at)
    pages = []
    queries = []
    for stratum, where in STRATA.items():
        for offset in range(0, PAGE_SIZE, page_size):
            limit = min(page_size, PAGE_SIZE - offset)
            params = {"$select": ",".join(FIELDS), "$where": where, "$limit": limit}
            query = {"stratum": stratum, "where": where, "limit": limit}
            if page_size < PAGE_SIZE:
                params.update({"$order": PUBLIC_PAGE_ORDER, "$offset": offset})
                query.update({"order": PUBLIC_PAGE_ORDER, "offset": offset})
            page = fetch(f"{API}?{urlencode(params)}")
            if not isinstance(page, list) or len(page) > limit:
                raise ValueError("NYC Open Data returned an unexpected row response.")
            pages.append(page)
            queries.append({**query, "received": len(page)})
            if len(page) < limit:
                break
    retrieved_at = datetime.now(timezone.utc)
    confirmed_metadata = fetch(CATALOG)
    if _source_time(confirmed_metadata, datetime.now(timezone.utc)) != as_of:
        raise ValueError("The publisher updated OATH during collection; retry for a single snapshot.")
    rows, quality = _sanitize(pages, as_of, secrets.token_bytes(32))
    if len(rows) < MIN_ROWS:
        raise ValueError(f"Collected only {len(rows)} usable rows; at least {MIN_ROWS} are required.")
    return {
        "origin": "official_nyc_open_data",
        "data_class": PUBLIC_REPLAY,
        "identifier_scheme": PUBLIC_TICKET_SCHEME,
        "note": PUBLIC_NOTE,
        "dataset_id": DATASET,
        "api_url": API,
        "metadata_url": CATALOG,
        "as_of": _iso(as_of),
        "fetch_started_at": _iso(started_at),
        "fetched_at": _iso(retrieved_at),
        "selected_fields": list(FIELDS),
        "queries": queries,
        "quality": quality,
        "inventory": _inventory(metadata, rows),
        "oath_rows": rows,
    }


def _lot_query(bbl):
    boroughs = ", ".join(f"'{name}'" for name, code in BOROUGH_CODES.items() if code == bbl[0])
    borough_field, block_field, lot_field = LOCATION_FIELDS

    def variants(component):
        # SoQL text comparison needs both padded and unpadded source values.
        plain = str(int(component))
        return ", ".join(f"'{plain.zfill(width)}'" for width in range(len(plain), len(component) + 1))

    return (
        f"upper({borough_field}) IN ({boroughs}) AND {block_field} IN ({variants(bbl[1:6])}) "
        f"AND {lot_field} IN ({variants(bbl[6:])})"
    )


def _utc_now():
    return datetime.now(timezone.utc)


def collect_operational(watches, *, key_secret: bytes, fetch=_fetch_json, clock=_utc_now, page_size=None):
    """Return an in-memory snapshot for currently consented building watches.

    Supply trusted, individually resolved subscriptions (or a host lookup
    callable evaluated before and after collection) and a secret held
    outside the repository. Use the same secret across snapshots and convert
    consented report tickets using operational_ticket_alias before verification.
    The returned snapshot is private even though the source dataset is public.
    Incomplete lots carry only a coverage reason. Their rows are discarded.
    """
    _validate_key(key_secret)
    page_size = PAGE_SIZE if page_size is None else page_size
    if type(page_size) is not int or not 1 <= page_size <= MAX_WATCH_PAGE_SIZE:
        raise ValueError(f"Operational OATH page size must be between 1 and {MAX_WATCH_PAGE_SIZE}.")
    lookup_watches = watches if callable(watches) else None
    watches = () if lookup_watches else tuple(watches)
    started_at = clock()
    initial = _consented_bbls(lookup_watches() if lookup_watches else watches, started_at)
    authorized = set(initial)
    if not authorized:
        raise ValueError("Operational OATH collection requires an active consented building watch.")
    if len(authorized) > MAX_WATCH_LOTS:
        raise ValueError("Operational OATH collection exceeded the building limit.")
    metadata = fetch(CATALOG)
    as_of = _source_time(metadata, clock())
    pages = []
    complete_bbls = set()
    incomplete_bbls = {}
    total_rows = 0
    requests = 0
    for bbl in sorted(authorized):
        lot_rows = []
        for offset in range(0, MAX_WATCH_ROWS, page_size):
            if requests >= MAX_WATCH_REQUESTS:
                incomplete_bbls[bbl] = "request_limit"
                break
            limit = min(page_size, MAX_WATCH_ROWS - offset)
            params = {
                "$select": ",".join(OPERATIONAL_FIELDS), "$where": _lot_query(bbl),
                "$order": "ticket_number, :id", "$limit": limit, "$offset": offset,
            }
            requests += 1
            page = fetch(f"{API}?{urlencode(params)}")
            if not isinstance(page, list):
                incomplete_bbls[bbl] = "invalid_page"
                break
            total_rows += len(page)
            if total_rows > MAX_OATH_SNAPSHOT_ROWS:
                raise ValueError("Operational OATH collection exceeded the snapshot row limit.")
            if len(page) > limit or not all(
                isinstance(row, dict) and derive_bbl(row) == bbl and _valid_ticket(row.get("ticket_number")) for row in page
            ):
                incomplete_bbls[bbl] = "invalid_page"
                break
            lot_rows.extend(page)
            if len(page) < limit:
                # An empty first response cannot distinguish an empty lot from
                # an unrecognized source location spelling or format.
                if lot_rows:
                    complete_bbls.add(bbl)
                    pages.append(lot_rows)
                else:
                    incomplete_bbls[bbl] = "unconfirmed_empty"
                break
        else:
            incomplete_bbls[bbl] = "lot_row_limit"
    retrieved_at = clock()
    confirmed_metadata = fetch(CATALOG)
    finished_at = clock()
    if _source_time(confirmed_metadata, finished_at) != as_of:
        raise ValueError("The publisher updated OATH during collection; no partial snapshot returned.")
    current = _consented_bbls(lookup_watches() if lookup_watches else watches, finished_at)
    authorized = {bbl for bbl in authorized if initial[bbl].items() & current.get(bbl, {}).items()}
    rows, quality = _sanitize(pages, as_of, key_secret, authorized_bbls=authorized)
    incomplete_bbls = {bbl: reason for bbl, reason in incomplete_bbls.items() if bbl in authorized}
    capped_lots = sum(reason == "lot_row_limit" for reason in incomplete_bbls.values())
    if capped_lots:
        quality["building_row_limit_reached"] = capped_lots
    return {
        "origin": "official_nyc_open_data", "data_class": PRIVATE_OPERATIONAL,
        "identifier_scheme": OPERATIONAL_TICKET_SCHEME, "dataset_id": DATASET,
        "api_url": API, "metadata_url": CATALOG,
        "as_of": _iso(as_of), "fetch_started_at": _iso(started_at), "fetched_at": _iso(retrieved_at),
        "selected_fields": list(OPERATIONAL_FIELDS), "quality": quality, "oath_rows": rows,
        "complete_bbls": sorted(complete_bbls & authorized),
        "incomplete_bbls": incomplete_bbls,
    }


def _is_public_snapshot(snapshot):
    fixed = {"origin": "official_nyc_open_data", "data_class": PUBLIC_REPLAY, "identifier_scheme": PUBLIC_TICKET_SCHEME,
             "note": PUBLIC_NOTE, "dataset_id": DATASET, "api_url": API, "metadata_url": CATALOG,
             "selected_fields": list(FIELDS)}
    envelope = {*fixed, "as_of", "fetch_started_at", "fetched_at", "queries", "quality", "inventory", "oath_rows"}
    return (
        isinstance(snapshot, dict) and set(snapshot) == envelope
        and all(snapshot[key] == value for key, value in fixed.items())
        and _valid_public_data(snapshot)
    )


def read_last_public_snapshot(path=OUTPUT, *, now=None):
    """Read a last-successful public replay file offline, preserving both clocks."""
    clock = _parse_instant(now) if now is not None else datetime.now(timezone.utc)
    if clock is None:
        raise ValueError("Invalid public snapshot inspection clock.")
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_RESPONSE_BYTES + 1)
        snapshot = json.loads(raw) if len(raw) <= MAX_RESPONSE_BYTES else None
    except FileNotFoundError:
        return {"status": "missing", "snapshot": None}
    except (OSError, ValueError, RecursionError):
        return {"status": "invalid", "snapshot": None}
    if not _is_public_snapshot(snapshot) or _parse_instant(snapshot["fetched_at"]) > clock:
        return {"status": "invalid", "snapshot": None}
    age = clock - _parse_instant(snapshot["as_of"])
    return {"status": "stale" if age > MAX_SNAPSHOT_AGE else "available", "snapshot": snapshot}


def _write_fixture(path, snapshot):
    if not _is_public_snapshot(snapshot):
        raise ValueError("Only the public replay format may be written as a fixture.")
    temporary_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as writer:
            temporary_path = Path(writer.name)
            json.dump(snapshot, writer, indent=2)
            writer.write("\n")
        temporary_path.replace(path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _valid_public_data(snapshot):
    as_of, started, fetched = (_parse_instant(snapshot[key]) for key in ("as_of", "fetch_started_at", "fetched_at"))
    if as_of is None or started is None or fetched is None or not as_of <= started <= fetched:
        return False
    rows, quality, inventory, queries = (snapshot[key] for key in ("oath_rows", "quality", "inventory", "queries"))
    allowed_quality = {"invalid_ticket_rows_skipped", "missing_hearing_date", "invalid_hearing_date",
                       "equivalent_duplicate_rows", "conflicting_tickets_excluded", *(f"unreviewed_{field}_values_omitted" for field in CODES)}

    def count(value):
        return type(value) is int and 0 <= value <= MAX_OATH_SNAPSHOT_ROWS

    if not isinstance(rows, list) or not MIN_ROWS <= len(rows) <= PAGE_SIZE * len(STRATA):
        return False
    aliases = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(FIELDS):
            return False
        alias, raw_date = row["ticket_number"], row["hearing_date"]
        if not isinstance(alias, str) or not re.fullmatch(r"[0-9a-f]{64}", alias) or alias in aliases:
            return False
        if raw_date is not None and (day := parse_sane_date(raw_date, today=as_of.date())) is None:
            return False
        if raw_date is not None and raw_date != day.isoformat():
            return False
        if any(row[field] is not None and (not isinstance(row[field], str) or row[field] not in codes | {"UNKNOWN"})
               for field, codes in CODES.items()):
            return False
        aliases.add(alias)
    if not isinstance(quality, dict) or set(quality) - allowed_quality or not all(map(count, quality.values())):
        return False
    if not _valid_public_queries(queries, len(rows)):
        return False
    if not isinstance(inventory, dict) or set(inventory) != set(CODES):
        return False
    for field, codes in CODES.items():
        profile = inventory[field]
        if not isinstance(profile, dict) or set(profile) != {"sample_value_counts", "sample_missing_or_omitted",
                                                           "catalog_distinct_non_null_count", "catalog_reviewed_top_values"}:
            return False
        counts, top = profile["sample_value_counts"], profile["catalog_reviewed_top_values"]
        cardinality = profile["catalog_distinct_non_null_count"]
        if (not isinstance(counts, dict) or set(counts) - codes or not all(map(count, counts.values()))
            or not count(profile["sample_missing_or_omitted"])
            or (cardinality is not None and (type(cardinality) is not int or cardinality < 0))
            or not isinstance(top, list) or len(top) > len(codes) or any(not isinstance(code, str) or code not in codes for code in top)):
            return False
    return True


def _valid_public_queries(queries, row_count):
    if not isinstance(queries, list) or not queries or not isinstance(queries[0], dict):
        return False
    page_size = queries[0].get("limit")
    if type(page_size) is not int or not MIN_PAGE_SIZE <= page_size <= PAGE_SIZE:
        return False
    pending = iter(queries)
    total_received = 0
    pages_checked = 0
    for stratum, where in STRATA.items():
        for offset in range(0, PAGE_SIZE, page_size):
            limit = min(page_size, PAGE_SIZE - offset)
            expected = {"stratum": stratum, "where": where, "limit": limit}
            if page_size < PAGE_SIZE:
                expected.update({"order": PUBLIC_PAGE_ORDER, "offset": offset})
            query = next(pending, None)
            if not isinstance(query, dict) or set(query) != {*expected, "received"}:
                return False
            if any(type(query[key]) is not type(value) or query[key] != value for key, value in expected.items()):
                return False
            received = query["received"]
            if type(received) is not int or not 0 <= received <= limit:
                return False
            pages_checked += 1
            total_received += received
            if received < limit:
                break
    return total_received >= row_count and pages_checked == len(queries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--inventory-only", action="store_true", help="Print the reviewed publisher catalog profile.")
    mode.add_argument("--last-successful", action="store_true", help="Inspect the saved replay snapshot without networking.")
    parser.add_argument("--page-size", type=int, default=PAGE_SIZE,
                        help=f"Rows per request ({MIN_PAGE_SIZE}–{PAGE_SIZE}).")
    args = parser.parse_args()
    try:
        if args.last_successful:
            result = read_last_public_snapshot()
            snapshot = result["snapshot"] or {}
            print(json.dumps({"status": result["status"], "data_class": PUBLIC_REPLAY,
                              "as_of": snapshot.get("as_of"), "fetched_at": snapshot.get("fetched_at"),
                              "rows": len(snapshot.get("oath_rows", []))}, indent=2))
            return
        if args.inventory_only:
            metadata = _fetch_json(CATALOG)
            as_of = _source_time(metadata, datetime.now(timezone.utc))
            print(json.dumps({
                "dataset_id": DATASET,
                "as_of": _iso(as_of),
                "metadata_url": CATALOG,
                "fields": _inventory(metadata, []),
            }, indent=2))
            return
        snapshot = collect(page_size=args.page_size)
        _write_fixture(OUTPUT, snapshot)
    except (OSError, ValueError) as problem:
        parser.exit(1, f"OATH collection failed: {problem}\n")
    print(f"Saved {len(snapshot['oath_rows'])} sanitized OATH rows, publisher as of {snapshot['as_of']}.")


if __name__ == "__main__":
    main()
