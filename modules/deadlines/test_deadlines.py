"""Tests for verify_summons, playbooks, packets, and service contract (Track B)."""
import json
from pathlib import Path
import unittest

import ledger
import packets
import playbooks
import service
import verify_summons

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "oath_sample.json"


class VerifySummonsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    def test_sample_cases_match_expected_states(self):
        inputs = {"oath_rows": self.fixture["oath_rows"], "as_of": self.fixture["as_of"]}
        for case in self.fixture["cases"]:
            result = verify_summons.verify_summons(case["report"], inputs)
            self.assertEqual(result["result"], case["expected_result"], case["fixture_id"])

    def test_third_party_names_are_dropped(self):
        cleaned = verify_summons.strip_names(self.fixture["oath_rows"][0])
        self.assertNotIn("respondent_last_name", cleaned)
        self.assertNotIn("SHOULD_BE_DROPPED", json.dumps(cleaned))


class PlaybookAndPacketTests(unittest.TestCase):
    def test_hearing_plan_computes_prep_and_75_day_window(self):
        plan = playbooks.hearing_plan("2027-01-19")
        self.assertEqual(plan["hearing_on"], "2027-01-19")
        self.assertEqual(plan["prep_by"], "2027-01-12")
        self.assertEqual(plan["missed_window_ends"], "2027-04-04")

    def test_junk_year_becomes_unknown(self):
        plan = playbooks.hearing_plan("5201-05-12")
        self.assertEqual(plan["hearing_on"], "UNKNOWN")

    def test_render_packet_proposes_tier_l_action(self):
        local_ledger = ledger.InMemoryLedger()
        action = packets.render_packet(
            "hearing_checklist",
            [{"kind": "oath_hearing", "source": "jz4z-kudi"}],
            user_id="u1",
            ledger=local_ledger,
        )
        self.assertEqual(action["tier"], "L")
        self.assertEqual(action["status"], "proposed")

    def test_service_exposes_fixed_contract_names(self):
        for name in ("verify_summons", "run_playbook", "deadlines_for", "render_packet", "propose_action", "decide"):
            self.assertTrue(callable(getattr(service, name)), name)
        for topic in ("goal.match", "report.verified", "report.contradicted"):
            self.assertIn(topic, service.handlers)


if __name__ == "__main__":
    unittest.main()
