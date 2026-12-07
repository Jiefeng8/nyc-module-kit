"""Regression checks for the loopback demo workflow in memory."""

from contextlib import closing
import unittest

from demo import DEMO_USER, Demo
from ledger import SQLiteLedger


class DemoTests(unittest.TestCase):
    def test_replay_scenarios_do_not_propose_without_verified_evidence(self):
        with closing(SQLiteLedger()) as ledger:
            demo = Demo(ledger)
            for day, scenario, expected in (("2027-01-20", "recorded", "contradicted"),
                                            ("2027-01-19", "missing", "unverifiable"),
                                            ("2027-01-19", "stale", "unverifiable")):
                with self.subTest(scenario=scenario):
                    demo.submit(day, scenario)
                    self.assertEqual(demo.verification["result"], expected)
                    with self.assertRaises(ValueError):
                        demo.propose("reminder")
            self.assertIn("snapshot is stale", demo.page())
            self.assertEqual(ledger.actions, {})

    def test_reminder_can_be_undone_by_its_owner(self):
        with closing(SQLiteLedger()) as ledger:
            demo = Demo(ledger)
            demo.submit("2027-01-19")
            self.assertIn("mailing or hand-delivery date", demo.page())
            self.assertNotIn("within 75 days of the missed date", demo.page())
            demo.propose("reminder")
            pending = demo.action("reminder")
            ledger.decide(pending["action_id"], "approve", plan_hash=pending["plan_hash"], user_id=DEMO_USER)
            self.assertIn("Undo reminder", demo.page())
            ledger.undo(pending["action_id"], user_id=DEMO_USER)
            self.assertIn("Hearing reminder: undone.", demo.page())
            self.assertNotIn("Reminder created", demo.page())
