"""Scoring for labelled OATH replay bundles."""

import argparse
import json
from pathlib import Path
import re
from secrets import token_bytes

if __package__:
    from . import verify_summons
else:
    import verify_summons

REPLAY_STATES = ("verified", "contradicted", "unverifiable")
VERIFIED_PRECISION_THRESHOLD = 0.90


def _replay_inputs(bundle, case):
    return {**{key: bundle[key] for key in ("oath_rows", "as_of", "now")}, **case.get("inputs", {})}


def _score_replay(outcomes):
    """Score expected rows versus actual columns, keeping undefined ratios explicit."""
    matrix = {expected: dict.fromkeys(REPLAY_STATES, 0) for expected in REPLAY_STATES}
    for expected, actual in outcomes:
        matrix[expected][actual] += 1
    precision, recall = {}, {}
    for state in REPLAY_STATES:
        correct = matrix[state][state]
        predicted = sum(row[state] for row in matrix.values())
        labelled = sum(matrix[state].values())
        precision[state] = correct / predicted if predicted else None
        recall[state] = correct / labelled if labelled else None
    verified_precision = precision["verified"]
    return {
        "confusion_matrix_expected_by_actual": matrix,
        "replay_precision": precision,
        "replay_recall": recall,
        "verified_precision_threshold": VERIFIED_PRECISION_THRESHOLD,
        "verified_precision_gate_passed": (
            verified_precision is not None and verified_precision >= VERIFIED_PRECISION_THRESHOLD
        ),
    }


def evaluate_synthetic_replay(bundle):
    """Run the labelled synthetic suite. Official history requires a separate run."""
    if bundle.get("origin") != "synthetic":
        raise ValueError("This evaluation harness accepts only the labelled synthetic bundle.")
    return _evaluate(bundle, _replay_inputs)


def _historical_inputs(bundle, case):
    inputs = case["inputs"]
    as_of = verify_summons._parse_instant(inputs.get("as_of"))
    captured = verify_summons._parse_instant(inputs.get("captured_at"))
    clock = verify_summons._parse_instant(inputs.get("now"))
    labelled = verify_summons._parse_instant(case.get("labelled_at"))
    rows = inputs.get("oath_rows")
    refs = (case.get("label_ref"), inputs.get("snapshot_ref"))
    if (any(value is None for value in (as_of, captured, clock, labelled))
        or not as_of <= captured <= clock or labelled < as_of
        or any(not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ref) for ref in refs)
        or inputs.get("identifier_scheme") not in verify_summons.PROTECTED_SCHEMES
        or not isinstance(rows, list) or len(rows) > verify_summons.MAX_OATH_SNAPSHOT_ROWS
        or any(not isinstance(row, dict) or set(row) - verify_summons.OATH_FIELDS
               or not verify_summons.PROTECTED_TICKET_PATTERN.fullmatch(verify_summons._ticket_number(row.get("ticket_number")))
               for row in rows)):
        raise ValueError("Historical replay needs protected rows, provenance references and valid observation clocks.")
    return inputs


def evaluate_historical_replay(bundle):
    """Score host-reviewed independent labels. Provenance requires external review."""
    if bundle.get("origin") != "official_history" or bundle.get("dataset_id") != "jz4z-kudi":
        raise ValueError("Historical replay requires the independently labelled official OATH history bundle.")
    return _evaluate(bundle, _historical_inputs)


def _evaluate(bundle, resolve_inputs):
    cases = bundle["cases"]
    ids = [case["fixture_id"] for case in cases]
    if (not 50 <= len(cases) <= 500 or any(not isinstance(i, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", i) for i in ids)
        or len(set(ids)) != len(cases)):
        raise ValueError("Replay requires 50 to 500 uniquely labelled cases.")
    outcomes, mismatches = [], []
    for case in cases:
        inputs = resolve_inputs(bundle, case)
        expected = case["expected_result"]
        if expected not in REPLAY_STATES or verify_summons._parse_instant(inputs["now"]) is None:
            raise ValueError(f"Invalid label or missing replay clock in {case['fixture_id']}.")
        actual = verify_summons.verify_summons(case["report"], inputs)["result"]
        if actual not in REPLAY_STATES:
            raise ValueError(f"Invalid verifier state in {case['fixture_id']}.")
        outcomes.append((expected, actual))
        if actual != expected:
            mismatches.append({"fixture_id": case["fixture_id"], "expected": expected, "actual": actual})
    return {
        "origin": bundle["origin"], "official_historical_replay_evaluated": bundle["origin"] == "official_history",
        "n_cases": len(cases), **_score_replay(outcomes), "mismatches": mismatches,
    }


def main():
    parser = argparse.ArgumentParser(description="Score an independently labelled, local OATH history bundle.")
    parser.add_argument("history", type=Path)
    parser.add_argument("--lead-time", action="store_true", help="Run the offline historical lead-time backtest.")
    args = parser.parse_args()
    try:
        with args.history.open("rb") as stream:
            payload = stream.read(8 * 1024 * 1024 + 1)
        if len(payload) > 8 * 1024 * 1024:
            raise ValueError("Oversized local history bundle.")
        bundle = json.loads(payload)
        if args.lead_time:
            if bundle.get("origin") != "official_history" or bundle.get("dataset_id") != "jz4z-kudi":
                raise ValueError("Historical lead time requires an official history bundle.")
            if __package__:
                from .playbooks import backtest_historical_lead_time
            else:
                from playbooks import backtest_historical_lead_time
            scores = backtest_historical_lead_time(bundle["frames"], bundle.get("watches"), bundle["labels"],
                                                  key_secret=token_bytes(32))
        else:
            scores = evaluate_historical_replay(bundle)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, RecursionError):
        parser.exit(1, "Historical replay rejected: check the bundle schema and provenance.\n")
    # Output only metrics and opaque case IDs.
    print(json.dumps(scores, indent=2))
    return 0 if args.lead_time or scores["verified_precision_gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
