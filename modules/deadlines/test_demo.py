"""Regression checks for the loopback demo workflow in memory."""

from contextlib import closing
import unittest

from demo import DEMO_USER, Demo
from ledger import SQLiteLedger


class DemoTests(unittest.TestCase):
    def test_duplicate_submissions_and_proposals_reuse_reminder(self):
        with closing(SQLiteLedger()) as ledger:
            demo = Demo(ledger)
            demo.submit("")
            demo.propose("reminder")
            original = demo.action("reminder")
            ledger.decide(original["action_id"], "approve", plan_hash=original["plan_hash"], user_id=DEMO_USER)
            for scenario in ("recorded", "urgent", "recorded"):
                demo.submit("", scenario)
                demo.propose("reminder")
                self.assertEqual(demo.action("reminder")["action_id"], original["action_id"])
            self.assertEqual(len(ledger.actions), 1)
            self.assertEqual(len(ledger.executor_registry.calendar_events), 1)

    def test_missed_hearing_demo_keeps_unknown_default_notice_date(self):
        with closing(SQLiteLedger()) as ledger:
            demo = Demo(ledger)
            demo.submit("", "missed")
            self.assertEqual(demo.verification["result"], "verified")
            self.assertEqual(demo.missed["answer"], "UNKNOWN")
            self.assertIn("Official OATH reopening guidance", demo.page())
            with self.assertRaises(ValueError):
                demo.propose("reminder")

    def test_urgent_and_rescheduled_scenarios_use_their_replay_clocks(self):
        with closing(SQLiteLedger()) as ledger:
            demo = Demo(ledger)
            demo.submit("", "urgent")
            self.assertEqual(demo.verification["result"], "verified")
            self.assertIn("preparation target has passed", demo.page())
            self.assertEqual(demo.hearing["prep_by"], "2027-01-12")
            demo.propose("reminder")
            pending = demo.action("reminder")
            self.assertIn("Reject hearing reminder", demo.page())
            ledger.decide(pending["action_id"], "reject", plan_hash=pending["plan_hash"], user_id=DEMO_USER)
            self.assertEqual(demo.action("reminder")["status"], "rejected")
            self.assertFalse(ledger.executor_registry.calendar_events)
            demo.submit("", "rescheduled")
            self.assertEqual(demo.verification["result"], "verified")
            self.assertEqual((demo.hearing["hearing_on"], demo.hearing["prep_by"]), ("2027-01-24", "2027-01-17"))

    def test_replay_scenarios_do_not_propose_without_verified_evidence(self):
        with closing(SQLiteLedger()) as ledger:
            demo = Demo(ledger)
            for day, scenario, expected in (("2027-01-20", "recorded", "contradicted"),
                                            ("2027-01-19", "missing", "unverifiable"),
                                            ("2027-01-19", "unavailable", "unverifiable"),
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
