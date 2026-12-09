"""Offline checks using the local December 7 OATH export.

Run with the deadlines tests, or run this file directly from the repo root.
The checks use official-record-derived inputs and constructed claims, without
independent historical labels. They never write a fixture or use the network.
"""

import csv
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import unittest
from unittest.mock import patch

import collect_oath
import playbooks
import verify_summons


CSV_PATH = Path(__file__).resolve().parents[2] / "local-data" / "OATH_sanitized_snapshot_20261207.csv"
# NYC Open Data reported a December 4 data update. The local export was made
# December 7. Neither date supplies an exact instant.
PUBLISHER_DAY = date(2026, 12, 4)
EXPORT_DAY = date(2026, 12, 7)
NEW_YORK_DECEMBER = timezone(timedelta(hours=-5))


def _local_day_start(day):
    return datetime.combine(day, time.min, NEW_YORK_DECEMBER)


def _load_replay_rows(path):
    fields = {"record_alias", *collect_oath.FIELDS} - {"ticket_number"}
    key = secrets.token_bytes(32)
    aliases = set()
    rows = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source, strict=True)
            if len(reader.fieldnames or []) != len(fields) or set(reader.fieldnames or []) != fields:
                raise ValueError("Unexpected OATH replay columns.")
            for row in reader:
                if None in row or None in row.values():
                    raise ValueError("Malformed OATH replay record.")
                alias = row["record_alias"]
                if not re.fullmatch(r"[A-Za-z0-9_-]{23}", alias) or alias in aliases:
                    raise ValueError("Invalid or duplicate snapshot alias.")
                aliases.add(alias)
                hearing_date = datetime.strptime(row["hearing_date"], "%m/%d/%Y").date().isoformat()
                if verify_summons.parse_sane_date(hearing_date, today=PUBLISHER_DAY) is None:
                    raise ValueError("Invalid OATH replay hearing date.")
                rows.append({
                    "ticket_number": hmac.new(key, alias.encode("ascii"), hashlib.sha256).hexdigest(),
                    "hearing_date": hearing_date,
                    "hearing_status": row["hearing_status"] or None,
                    "hearing_result": row["hearing_result"] or None,
                })
    except (csv.Error, OSError, ValueError):
        raise ValueError("Could not read the local OATH export in the expected replay format.") from None
    return rows


@unittest.skipUnless(CSV_PATH.is_file(), "Local official OATH CSV is unavailable")
class OfficialOathReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = _load_replay_rows(CSV_PATH)

    def _verify(self, row, as_of, now):
        report = {"claim": {"summons_number": row["ticket_number"], "hearing_date": row["hearing_date"]}}
        return verify_summons.verify_summons(report, {
            "oath_rows": self.rows, "as_of": as_of.isoformat(), "now": now.isoformat(),
        })

    def test_constructed_date_claims_for_observed_status_and_result_pairs(self):
        cases = {
            "completed": lambda row: row["hearing_status"] == "HEARING COMPLETED",
            "missing status": lambda row: row["hearing_status"] is None and row["hearing_result"] is not None,
            "missing result": lambda row: row["hearing_status"] is not None and row["hearing_result"] is None,
            "unfamiliar result": lambda row: row["hearing_result"] is not None
            and row["hearing_result"] not in collect_oath.KNOWN_RESULT,
            "rescheduled with prior default": lambda row: row["hearing_status"] == "RESCHEDULED"
            and row["hearing_result"] == "DEFAULTED",
        }
        self.assertEqual(len(self.rows), 4823)
        # A modeled fresh clock exercises matching only. It is not export provenance.
        modeled = _local_day_start(PUBLISHER_DAY)
        for name, matches in cases.items():
            with self.subTest(case=name):
                row = next((row for row in self.rows if matches(row)), None)
                self.assertIsNotNone(row, "Expected combination is absent from the export.")
                self.assertEqual(self._verify(row, modeled, modeled)["result"], "verified")

    def test_rescheduled_prior_default_cannot_schedule_missed_hearing_notification(self):
        row = next((row for row in self.rows if (row["hearing_status"], row["hearing_result"])
                    == ("RESCHEDULED", "DEFAULTED")), None)
        self.assertIsNotNone(row, "Expected rescheduled/defaulted combination is absent.")
        # Model a fresh observation after the hearing so neither staleness nor
        # a future hearing can mask incorrect default classification.
        modeled = _local_day_start(date.fromisoformat(row["hearing_date"]) + timedelta(days=1))
        trigger = {**row, "source": collect_oath.DATASET, "as_of": modeled.isoformat(),
                   "key_hash": row["ticket_number"]}
        with patch.object(playbooks, "_open_deadlines") as open_storage:
            reply = playbooks.run_playbook(playbooks.MISSED_HEARING, trigger, user_id="offline-replay",
                                           now=modeled.isoformat())
        self.assertEqual(reply["reason"], "OATH evidence does not establish a missed hearing in default.")
        open_storage.assert_not_called()

    def test_publisher_day_is_stale_by_export_day(self):
        # Bound both date-only observations as New York calendar days. The
        # first instant of the export day is already >48 hours after every
        # instant on the publisher day. The bounds are test inputs only.
        latest_source = _local_day_start(PUBLISHER_DAY + timedelta(days=1)) - timedelta(microseconds=1)
        earliest_export = _local_day_start(EXPORT_DAY)
        self.assertGreater(earliest_export - latest_source, verify_summons.MAX_SNAPSHOT_AGE)
        reply = self._verify(self.rows[0], latest_source, earliest_export)
        self.assertEqual(reply["result"], "unverifiable")
        self.assertIn("stale", reply["explanation"])

    def test_controlled_conflict_and_missing_row_withhold_record_derived_claim(self):
        original = next(row for row in self.rows if row["hearing_status"] == "RESCHEDULED")
        modeled = _local_day_start(PUBLISHER_DAY).isoformat()
        claim = {"claim": {"summons_number": original["ticket_number"], "hearing_date": original["hearing_date"]}}
        other_day = (date.fromisoformat(original["hearing_date"]) + timedelta(days=1)).isoformat()
        conflicting = {**original, "hearing_date": other_day}
        # Construct both adverse conditions from the same real row. They make
        # no assertion about the publisher having returned either condition.
        for rows, reason in (([], "No exact summons number matched"), ([original, conflicting], "conflict")):
            with self.subTest(condition=reason):
                checked = verify_summons.verify_summons(claim, {"oath_rows": rows, "as_of": modeled, "now": modeled})
                self.assertEqual(checked["result"], "unverifiable")
                self.assertIn(reason, checked["explanation"])


if __name__ == "__main__":
    unittest.main()
