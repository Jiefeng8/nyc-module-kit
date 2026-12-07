"""Tests for the approval ledger stub (Track A). Runs offline with no keys."""
from datetime import datetime, timedelta, timezone
import unittest

from ledger import InMemoryLedger

T0 = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = InMemoryLedger()

    def _propose(self, user_id="u1", now=T0):
        return self.ledger.propose_action(
            user_id,
            type="calendar.create_event",
            tier="A",
            payload={"hearing_on": "2027-01-19"},
            preview="Add OATH hearing reminder for 2027-01-19",
            now=now,
        )

    def test_propose_approve_and_idempotent_retry(self):
        proposed = self._propose()
        self.assertEqual(proposed["status"], "proposed")

        executed = self.ledger.decide(
            proposed["action_id"],
            "approve",
            plan_hash=proposed["plan_hash"],
            user_id="u1",
            now=T0 + timedelta(minutes=2),
        )
        self.assertEqual(executed["status"], "executed")
        self.assertTrue(executed["receipt"]["ok"])

        # Approving the same hash a second time returns the first receipt.
        retried = self.ledger.decide(
            proposed["action_id"],
            "approve",
            plan_hash=proposed["plan_hash"],
            user_id="u1",
            now=T0 + timedelta(minutes=3),
        )
        self.assertEqual(retried["receipt"], executed["receipt"])

    def test_wrong_hash_or_user_is_rejected(self):
        proposed = self._propose()
        with self.assertRaises(ValueError):
            self.ledger.decide(proposed["action_id"], "approve", plan_hash="sha256:wrong", user_id="u1", now=T0)
        with self.assertRaises(PermissionError):
            self.ledger.decide(proposed["action_id"], "approve", plan_hash=proposed["plan_hash"], user_id="u2", now=T0)

    def test_action_expires_after_15_minutes(self):
        proposed = self._propose()
        with self.assertRaises(TimeoutError):
            self.ledger.decide(
                proposed["action_id"],
                "approve",
                plan_hash=proposed["plan_hash"],
                user_id="u1",
                now=T0 + timedelta(minutes=16),
            )
        self.assertEqual(self.ledger.list_pending_approvals("u1", now=T0 + timedelta(minutes=16)), [])

    def test_undo_within_window_and_pause_autonomy(self):
        proposed = self._propose()
        self.ledger.decide(proposed["action_id"], "approve", plan_hash=proposed["plan_hash"], user_id="u1", now=T0)
        undone = self.ledger.undo(proposed["action_id"], now=T0 + timedelta(hours=1))
        self.assertEqual(undone["status"], "undone")

        paused = self.ledger.pause_autonomy("u1", True)
        self.assertTrue(paused["paused"])
        self.assertIn("u1", self.ledger.paused_users)


if __name__ == "__main__":
    unittest.main()
