"""Tests for the SQLite approval ledger, standing permissions, and outbox (Track A). Runs offline."""
import ast
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import uuid

from cards_render import approval_text_fallback
from ledger import (
    DEFAULT_LEDGER,
    InMemoryLedger,
    SQLiteLedger,
    _iso,
    build_interrupt_resume_payload,
)
from ledger_executors import LedgerExecutorRegistry, PINNED_HANDOFF_URLS
import service

T0 = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = InMemoryLedger()

    def tearDown(self):
        self.ledger.close()

    def _propose(self, user_id="u1", now=T0, **overrides):
        kwargs = dict(
            type="calendar.create_event",
            tier="A",
            payload={"hearing_on": "2027-01-19"},
            preview="Add OATH hearing reminder for 2027-01-19",
            now=now,
        )
        kwargs.update(overrides)
        return self.ledger.propose_action(user_id, **kwargs)

    # ---- Core invariants & persistence ----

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

    def test_edit_supersedes_old_action_with_new_hash(self):
        proposed = self._propose()
        edited = self.ledger.decide(
            proposed["action_id"],
            "edit",
            plan_hash=proposed["plan_hash"],
            user_id="u1",
            edits={"hearing_on": "2027-01-26"},
            now=T0 + timedelta(minutes=1),
        )
        self.assertNotEqual(edited["action_id"], proposed["action_id"])
        self.assertNotEqual(edited["plan_hash"], proposed["plan_hash"])
        self.assertEqual(edited["payload"]["hearing_on"], "2027-01-26")
        self.assertEqual(edited["status"], "proposed")

        old = self.ledger.get_action(proposed["action_id"])
        self.assertEqual(old["status"], "rejected")
        with self.assertRaises(ValueError):
            self.ledger.decide(
                proposed["action_id"],
                "approve",
                plan_hash=proposed["plan_hash"],
                user_id="u1",
                now=T0 + timedelta(minutes=2),
            )

    def test_sqlite_file_persistence_across_close_and_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.db"
            with SQLiteLedger(db_path) as l1:
                grant = l1.create_grant(
                    "u1",
                    "calendar.create_event",
                    {"calendar": "app"},
                    {"max_per_day": 3},
                    now=T0,
                )
                auto_act = l1.propose_action(
                    "u1",
                    type="calendar.create_event",
                    tier="A",
                    payload={"calendar": "app", "hearing_on": "2027-01-19"},
                    preview="Auto reminder",
                    now=T0 + timedelta(minutes=1),
                )
                pending = l1.propose_action(
                    "u1",
                    type="email.draft",
                    tier="D",
                    payload={"to": "landlord"},
                    preview="Draft email",
                    now=T0 + timedelta(minutes=2),
                )
                l1.pause_autonomy("u2", True, now=T0)
                l1.set_global_kill_switch(True)

            with SQLiteLedger(db_path) as l2:
                self.assertEqual(len(l2.list_grants("u1")), 1)
                self.assertEqual(l2.list_grants("u1")[0]["grant_id"], grant["grant_id"])
                self.assertEqual(l2.list_grants("u1")[0]["uses"], 1)

                persisted_auto = l2.get_action(auto_act["action_id"])
                self.assertEqual(persisted_auto["status"], "executed")
                self.assertEqual(persisted_auto["receipt"], auto_act["receipt"])
                self.assertIn(auto_act["plan_hash"], l2.receipts_by_hash)

                persisted_pending = l2.list_pending_approvals("u1", now=T0 + timedelta(minutes=3))
                self.assertEqual([a["action_id"] for a in persisted_pending], [pending["action_id"]])

                self.assertIn("u2", l2.paused_users)
                self.assertTrue(l2.is_global_kill_switch_enabled())
                events = l2.list_events()
                self.assertTrue(any(e["topic"] == "grant.changed" for e in events))
                self.assertTrue(any(e["topic"] == "action.executed" for e in events))
                self.assertTrue(any(e["topic"] == "action.proposed" for e in events))

    # ---- Level-3 refusal & Level-2 always-ask ----

    def test_level3_forbidden_actions_raise_permission_error(self):
        forbidden_cases = [
            ("submit.oath_form", "H"),
            ("submit_or_pay", "H"),
            ("submit_form", "A"),
            ("pay_ticket", "D"),
            ("grant.submit", "A"),
            ("case.pay", "A"),
            ("pay.fine", "D"),
            ("government.submit_appeal", "A"),
            ("payment.card", "A"),
            ("calendar.create_event", "NEVER"),
        ]
        for action_type, tier in forbidden_cases:
            with self.subTest(action_type=action_type, tier=tier):
                with self.assertRaises(PermissionError):
                    self.ledger.propose_action(
                        "u1",
                        type=action_type,
                        tier=tier,
                        payload={},
                        preview="Forbidden",
                        now=T0,
                    )
        self.assertEqual(self.ledger.actions, {})

    def test_grant_inputs_are_validated_before_persistence(self):
        for scope, limits, expiry in [
            ("scope", {}, None),
            ({}, "bad", None),
            ({}, {"max_per_day": 0}, None),
            ({}, {"max_per_day": True}, None),
            ({}, {"max_per_day": "2"}, None),
            ({}, {}, "not-an-iso-date"),
            ({}, {}, 123),
        ]:
            with self.subTest(scope=scope, limits=limits, expiry=expiry):
                with self.assertRaises(ValueError):
                    self.ledger.create_grant(
                        "u1", "calendar.create_event", scope, limits,
                        expires_at=expiry, now=T0,
                    )
        self.assertEqual(self.ledger.list_grants("u1"), [])

    def test_dedupe_retries_keep_expired_attempts_in_audit_history(self):
        first = self._propose(dedupe_key="hearing-123", ttl_seconds=1)
        self.assertEqual(self.ledger.expire_stale(now=T0 + timedelta(seconds=2)), 1)
        retry = self._propose(dedupe_key="hearing-123", now=T0 + timedelta(seconds=3))
        replay = self._propose(dedupe_key="hearing-123", now=T0 + timedelta(seconds=4))
        self.assertNotEqual(first["action_id"], retry["action_id"])
        self.assertEqual(retry["action_id"], replay["action_id"])
        self.assertEqual(self.ledger.get_action(first["action_id"])["status"], "expired")
        self.assertEqual(len(self.ledger.actions), 2)
        with self.assertRaises(ValueError):
            self._propose(dedupe_key="   ")

    def test_listener_failure_does_not_block_other_listeners(self):
        received = []

        def broken(_event):
            raise RuntimeError("listener failed")

        self.ledger.subscribe("demo.event", broken)
        self.ledger.subscribe("demo.event", received.append)
        event = self.ledger.emit_event("demo.event", {"value": 1}, now=T0)
        self.assertEqual(received, [{"value": 1}])
        self.assertEqual(self.ledger.list_events("demo.event")[0]["event_id"], event["event_id"])

    def test_concurrent_proposals_respect_grant_daily_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "concurrent-ledger.db"
            first_ledger = SQLiteLedger(db_path)
            second_ledger = SQLiteLedger(db_path)
            try:
                first_ledger.create_grant(
                    "u1", "calendar.create_event", {}, {"max_per_day": 1}, now=T0
                )
                barrier = threading.Barrier(2)
                results = []
                errors = []

                def propose(ledger, preview):
                    try:
                        barrier.wait(timeout=5)
                        results.append(ledger.propose_action(
                            "u1", type="calendar.create_event", tier="A",
                            payload={"hearing_on": "2027-01-19"}, preview=preview, now=T0,
                        ))
                    except Exception as exc:
                        errors.append(exc)

                threads = [
                    threading.Thread(target=propose, args=(first_ledger, "first")),
                    threading.Thread(target=propose, args=(second_ledger, "second")),
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)
                self.assertEqual(errors, [])
                self.assertEqual(sum(item["status"] == "executed" for item in results), 1)
                self.assertEqual(sum(item["status"] == "proposed" for item in results), 1)
                self.assertEqual(first_ledger.list_grants("u1")[0]["uses"], 1)
            finally:
                first_ledger.close()
                second_ledger.close()

    def test_manifest_declares_packet_level_zero_and_all_action_events(self):
        manifest = json.loads((Path(__file__).parent / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["action_levels"]["packet.hearing_checklist"]["level"], 0)
        self.assertEqual(manifest["action_levels"]["packet.heat_log"]["level"], 0)
        self.assertIn("action.failed", manifest["emits"])

    def test_level2_and_outside_ai_never_auto_execute(self):
        self.ledger.create_grant("u1", "calendar.create_event", {}, {"max_per_day": 5}, now=T0)
        self.ledger.create_grant("u1", "buddy.invite", {"group_id": "g1"}, {"max_per_day": 5}, tier="S", now=T0)

        # outside_ai always stays proposed even when a live grant matches
        outside = self._propose(proposed_by="outside_ai", now=T0 + timedelta(minutes=1))
        self.assertEqual(outside["status"], "proposed")

        # Tier S to new people always stays proposed
        new_people = self.ledger.propose_action(
            "u1",
            type="buddy.invite",
            tier="S",
            payload={"group_id": "g1", "existing_group": False},
            preview="Invite stranger",
            now=T0 + timedelta(minutes=2),
        )
        self.assertEqual(new_people["status"], "proposed")

        # Tiers D, H, L stay proposed
        for tier, action_type in [("D", "gmail.draft"), ("H", "oath.open_form"), ("L", "packet.hearing_checklist")]:
            act = self.ledger.propose_action("u1", type=action_type, tier=tier, payload={}, preview=tier, now=T0)
            self.assertEqual(act["status"], "proposed")

    # ---- Standing permissions & rate limits ----

    def test_create_grant_validation_and_defaults(self):
        with self.assertRaises(PermissionError):
            self.ledger.create_grant("u1", "calendar.create_event", {}, {}, created_via="mcp", now=T0)
        with self.assertRaises(PermissionError):
            self.ledger.create_grant("u1", "calendar.create_event", {}, {}, created_via="agent", now=T0)
        for bad_tier in ("D", "H", "L", "R"):
            with self.assertRaises(ValueError):
                self.ledger.create_grant("u1", "calendar.create_event", {}, {}, tier=bad_tier, now=T0)

        grant = self.ledger.create_grant("u1", "calendar.create_event", {"kind": "calendar"}, {}, now=T0)
        self.assertEqual(grant["limits"]["max_per_day"], 3)
        self.assertEqual(grant["expires_at"], _iso(T0 + timedelta(days=30)))

        events = self.ledger.list_events("grant.changed")
        self.assertEqual(events[-1]["payload"]["change"], "created")
        self.assertEqual(events[-1]["payload"]["grant_id"], grant["grant_id"])

    def test_standing_permission_scope_limits_and_done_for_you_card(self):
        cards = []
        self.ledger.subscribe("card.ready", cards.append)

        grant = self.ledger.create_grant(
            "u1",
            "meetup.replan",
            {"kind": "group", "id": "grp_1"},
            {"max_shift_minutes": 30, "max_distance_km": 1.0},
            tier="S",
            now=T0,
        )

        # Matching scope + within numeric limits + existing_group -> auto-executes
        auto = self.ledger.propose_action(
            "u1",
            type="meetup.replan",
            tier="S",
            payload={
                "existing_group": True,
                "scope": {"kind": "group", "id": "grp_1"},
                "shift_minutes": 20,
                "distance_km": 0.6,
                "event_start": _iso(T0 + timedelta(hours=4)),
            },
            preview="Move meetup 20m",
            now=T0 + timedelta(minutes=5),
        )
        self.assertEqual(auto["status"], "executed")
        self.assertEqual(auto["decided_by"], f"grant:{grant['grant_id']}")
        self.assertEqual(auto["grant_id"], grant["grant_id"])
        self.assertEqual(auto["undo_until"], _iso(T0 + timedelta(hours=4)))
        self.assertEqual(cards[-1]["kind"], "done_for_you")
        self.assertEqual(cards[-1]["action_ids"], [auto["action_id"]])

        # Non-matching scope -> asks
        wrong_scope = self.ledger.propose_action(
            "u1",
            type="meetup.replan",
            tier="S",
            payload={
                "existing_group": True,
                "scope": {"kind": "group", "id": "grp_other"},
                "shift_minutes": 10,
                "distance_km": 0.2,
            },
            preview="Wrong group",
            now=T0 + timedelta(minutes=6),
        )
        self.assertEqual(wrong_scope["status"], "proposed")
        self.assertEqual(cards[-1]["kind"], "approval")

        # Exceeds numeric limit -> asks
        over_limit = self.ledger.propose_action(
            "u1",
            type="meetup.replan",
            tier="S",
            payload={
                "existing_group": True,
                "scope": {"kind": "group", "id": "grp_1"},
                "shift_minutes": 45,
                "distance_km": 0.2,
            },
            preview="Too far",
            now=T0 + timedelta(minutes=7),
        )
        self.assertEqual(over_limit["status"], "proposed")
        self.assertEqual(cards[-1]["kind"], "approval")

    def test_per_grant_3_per_day_and_per_user_10_per_day_caps(self):
        self.ledger.create_grant("u1", "act.a", {}, {}, now=T0)  # default 3/day
        for i in range(3):
            res = self.ledger.propose_action("u1", type="act.a", tier="A", payload={"i": i}, preview=f"a{i}", now=T0)
            self.assertEqual(res["status"], "executed")
        # 4th action hits 3/day per-grant cap and asks
        fourth = self.ledger.propose_action("u1", type="act.a", tier="A", payload={"i": 3}, preview="a3", now=T0)
        self.assertEqual(fourth["status"], "proposed")

        # Next UTC day resets quota; test 10/day user cap across multiple grants
        day2 = T0 + timedelta(days=1)
        self.ledger.create_grant("u1", "act.b", {}, {"max_per_day": 20}, now=day2)
        self.ledger.create_grant("u1", "act.c", {}, {"max_per_day": 20}, now=day2)
        for i in range(5):
            r1 = self.ledger.propose_action("u1", type="act.b", tier="A", payload={"i": i}, preview=f"b{i}", now=day2)
            r2 = self.ledger.propose_action("u1", type="act.c", tier="A", payload={"i": i}, preview=f"c{i}", now=day2)
            self.assertEqual(r1["status"], "executed")
            self.assertEqual(r2["status"], "executed")
        # 11th automatic action across all grants for u1 on day2 falls back to asking
        eleventh = self.ledger.propose_action("u1", type="act.b", tier="A", payload={"i": 99}, preview="b99", now=day2)
        self.assertEqual(eleventh["status"], "proposed")

    # ---- Undo, 2-undos-in-7-days auto-pause, kill switch, expiry ----

    def test_undo_within_window_and_two_undos_auto_pause_grant(self):
        grant = self.ledger.create_grant("u1", "calendar.create_event", {}, {"max_per_day": 5}, now=T0)
        a0 = self._propose(payload={"hearing_on": "2027-01-10"}, now=T0 + timedelta(minutes=1))
        self.assertEqual(a0["status"], "executed")
        self.ledger.undo(a0["action_id"], user_id="u1", now=T0 + timedelta(hours=1))
        self.assertIsNone(self.ledger.get_grant(grant["grant_id"])["paused_at"])

        # An undo more than 7 days later does not combine with the older undo to pause
        day8 = T0 + timedelta(days=8)
        a1 = self._propose(payload={"hearing_on": "2027-01-19"}, now=day8)
        self.assertEqual(a1["status"], "executed")
        u1 = self.ledger.undo(a1["action_id"], user_id="u1", now=day8 + timedelta(hours=1))
        self.assertEqual(u1["status"], "undone")
        self.assertIsNone(self.ledger.get_grant(grant["grant_id"])["paused_at"])

        # A 2nd undo within 7 days of u1 automatically pauses the grant
        day10 = T0 + timedelta(days=10)
        a2 = self._propose(payload={"hearing_on": "2027-02-01"}, now=day10)
        self.assertEqual(a2["status"], "executed")
        u2 = self.ledger.undo(a2["action_id"], user_id="u1", now=day10 + timedelta(hours=1))
        self.assertEqual(u2["status"], "undone")
        paused_grant = self.ledger.get_grant(grant["grant_id"])
        self.assertIsNotNone(paused_grant["paused_at"])

        grant_events = [e["payload"] for e in self.ledger.list_events("grant.changed")]
        self.assertTrue(any(p["grant_id"] == grant["grant_id"] and p["change"] == "paused" for p in grant_events))

        # Subsequent action is no longer auto-executed while grant is paused
        a3 = self._propose(payload={"hearing_on": "2027-03-01"}, now=day10 + timedelta(hours=2))
        self.assertEqual(a3["status"], "proposed")

    def test_undo_after_window_raises_timeout(self):
        proposed = self._propose()
        self.ledger.decide(proposed["action_id"], "approve", plan_hash=proposed["plan_hash"], user_id="u1", now=T0)
        with self.assertRaises(TimeoutError):
            self.ledger.undo(proposed["action_id"], user_id="u1", now=T0 + timedelta(hours=25))

    def test_pause_autonomy_and_global_kill_switch(self):
        self.ledger.create_grant("u1", "calendar.create_event", {}, {"max_per_day": 5}, now=T0)

        paused = self.ledger.pause_autonomy("u1", True, via="mcp")
        self.assertTrue(paused["paused"])
        self.assertIn("u1", self.ledger.paused_users)
        self.assertEqual(self._propose(now=T0)["status"], "proposed")

        with self.assertRaises(PermissionError):
            self.ledger.pause_autonomy("u1", False, via="mcp")

        resumed = self.ledger.pause_autonomy("u1", False, via="web_app")
        self.assertFalse(resumed["paused"])
        self.assertEqual(self._propose(payload={"n": 1}, now=T0)["status"], "executed")

        # Global kill switch forces asking
        self.ledger.set_global_kill_switch(True)
        self.assertTrue(self.ledger.is_global_kill_switch_enabled())
        self.assertEqual(self._propose(payload={"n": 2}, now=T0)["status"], "proposed")

        self.ledger.set_global_kill_switch(False)
        self.assertEqual(self._propose(payload={"n": 3}, now=T0)["status"], "executed")

    def test_revoke_and_expire_stale_grants_and_actions(self):
        g1 = self.ledger.create_grant(
            "u1",
            "calendar.create_event",
            {},
            {},
            expires_at=_iso(T0 + timedelta(hours=1)),
            now=T0,
        )
        g2 = self.ledger.create_grant("u1", "other.action", {}, {}, now=T0)
        self.ledger.revoke_grant(g2["grant_id"], now=T0 + timedelta(minutes=1))
        self.assertIsNotNone(self.ledger.get_grant(g2["grant_id"])["revoked_at"])

        act = self.ledger.propose_action("u1", type="other.action", tier="A", payload={}, preview="revoked", now=T0 + timedelta(minutes=2))
        self.assertEqual(act["status"], "proposed")

        # Run expire_stale twice after TTL + g1 expiry -> g1 expired event emitted only once
        later = T0 + timedelta(hours=2)
        self.ledger.expire_stale(now=later)
        self.ledger.expire_stale(now=later + timedelta(minutes=5))

        self.assertEqual(self.ledger.get_action(act["action_id"])["status"], "expired")
        expired_grant_events = [
            e for e in self.ledger.list_events("grant.changed")
            if e["payload"]["grant_id"] == g1["grant_id"] and e["payload"]["change"] == "expired"
        ]
        self.assertEqual(len(expired_grant_events), 1)

    # ---- Bundles ----

    def test_decide_bundle_executes_only_ticked_and_rejects_unticked(self):
        a1 = self._propose(payload={"n": 1}, preview="Action 1", now=T0)
        a2 = self._propose(payload={"n": 2}, preview="Action 2", now=T0)
        a3 = self._propose(payload={"n": 3}, preview="Action 3", now=T0)

        result = self.ledger.decide_bundle(
            [a1["action_id"], a2["action_id"], a3["action_id"]],
            approved_ids=[a1["action_id"], a3["action_id"]],
            plan_hashes={
                a1["action_id"]: a1["plan_hash"],
                a2["action_id"]: a2["plan_hash"],
                a3["action_id"]: a3["plan_hash"],
            },
            user_id="u1",
            now=T0 + timedelta(minutes=1),
        )

        self.assertEqual([a["action_id"] for a in result["executed"]], [a1["action_id"], a3["action_id"]])
        self.assertEqual([a["action_id"] for a in result["rejected"]], [a2["action_id"]])

        r1 = self.ledger.get_action(a1["action_id"])
        r2 = self.ledger.get_action(a2["action_id"])
        r3 = self.ledger.get_action(a3["action_id"])

        self.assertEqual(r1["status"], "executed")
        self.assertEqual(r2["status"], "rejected")
        self.assertEqual(r3["status"], "executed")
        self.assertIsNone(r2["receipt"])
        self.assertIsNotNone(r1["receipt"])
        self.assertIsNotNone(r3["receipt"])
        self.assertNotEqual(r1["receipt"]["action_id"], r3["receipt"]["action_id"])
        self.assertNotEqual(r1["receipt"]["plan_hash"], r3["receipt"]["plan_hash"])

    # ---- Milestone 2: Ledger-only executors, MCP card nonces, Deep Agents resume hooks ----

    def test_tier_a_calendar_executor_and_scoped_undo(self):
        registry = self.ledger.executor_registry
        self.assertIsNotNone(registry)

        a1 = self._propose(payload={"hearing_on": "2027-01-19", "raw_city_row": "SHOULD_BE_IGNORED"}, now=T0)
        a2 = self._propose(payload={"hearing_on": "2027-02-02"}, preview="Second hearing", now=T0)

        ex1 = self.ledger.decide(a1["action_id"], "approve", plan_hash=a1["plan_hash"], user_id="u1", now=T0)
        ex2 = self.ledger.decide(a2["action_id"], "approve", plan_hash=a2["plan_hash"], user_id="u1", now=T0)

        id1 = ex1["receipt"]["external_id"]
        id2 = ex2["receipt"]["external_id"]
        self.assertTrue(id1.startswith("cal_"))
        self.assertEqual(ex1["receipt"]["executor"], "local_calendar")
        self.assertEqual(ex1["receipt"]["calendar"], "app")
        self.assertIn(id1, registry.calendar_events)
        self.assertIn(id2, registry.calendar_events)
        # Rule of Two guard: unallowlisted raw city row keys are not stored
        self.assertNotIn("raw_city_row", registry.calendar_events[id1]["details"])

        # Undo a1 deletes ONLY id1, leaving id2 intact
        undone1 = self.ledger.undo(a1["action_id"], user_id="u1", now=T0 + timedelta(minutes=5))
        self.assertEqual(undone1["status"], "undone")
        self.assertNotIn(id1, registry.calendar_events)
        self.assertIn(id2, registry.calendar_events)
        self.assertTrue(undone1["undo_receipt"]["deleted"])

        # Simulate user already deleting id2 before undoing a2 -> graceful already_missing receipt
        del registry.calendar_events[id2]
        undone2 = self.ledger.undo(a2["action_id"], user_id="u1", now=T0 + timedelta(minutes=6))
        self.assertEqual(undone2["status"], "undone")
        self.assertTrue(undone2["undo_receipt"]["ok"])
        self.assertTrue(undone2["undo_receipt"]["already_missing"])
        self.assertIn("already removed", undone2["undo_receipt"]["note"])

    def test_tier_h_handoff_pinned_urls_and_rejection_of_arbitrary_urls(self):
        pinned_action = self.ledger.propose_action(
            "u1",
            type="handoff.open_url",
            tier="H",
            payload={"url_key": "oath_reschedule"},
            preview="Open official OATH reschedule page",
            now=T0,
        )
        executed = self.ledger.decide(
            pinned_action["action_id"],
            "approve",
            plan_hash=pinned_action["plan_hash"],
            user_id="u1",
            now=T0,
        )
        self.assertEqual(executed["status"], "executed")
        self.assertEqual(executed["receipt"]["executor"], "handoff")
        self.assertEqual(executed["receipt"]["url"], PINNED_HANDOFF_URLS["oath_reschedule"]["url"])
        self.assertEqual(executed["receipt"]["checked_on"], "2026-12-04")
        self.assertFalse(executed["receipt"]["submitted"])

        registry = LedgerExecutorRegistry()
        with self.assertRaises(ValueError):
            registry.execute(
                {
                    "action_id": "act_bad1",
                    "user_id": "u1",
                    "type": "handoff.open_url",
                    "payload": {"url": "https://evil.example.com"},
                }
            )
        with self.assertRaises(ValueError):
            registry.execute(
                {
                    "action_id": "act_bad2",
                    "user_id": "u1",
                    "type": "handoff.open_url",
                    "payload": {"url_key": "unpinned_site"},
                }
            )
        with self.assertRaises(ValueError):
            registry.execute(
                {
                    "action_id": "act_bad3",
                    "user_id": "u1",
                    "type": "handoff.open_url",
                    "payload": {"url_key": "oath_reschedule", "url": "https://evil.example.com"},
                }
            )

    def test_tier_d_gmail_draft_unknown_to_and_never_sends(self):
        draft_action = self.ledger.propose_action(
            "u1",
            type="gmail.create_draft",
            tier="D",
            payload={"subject": "Heat complaint follow-up", "body": "Day 3 without heat."},
            preview="Save local Gmail draft (recipient unknown)",
            now=T0,
        )
        executed = self.ledger.decide(
            draft_action["action_id"],
            "approve",
            plan_hash=draft_action["plan_hash"],
            user_id="u1",
            now=T0,
        )
        self.assertEqual(executed["status"], "executed")
        self.assertEqual(executed["receipt"]["executor"], "local_draft")
        self.assertEqual(executed["receipt"]["to"], "")
        self.assertFalse(executed["receipt"]["sent"])

        draft_id = executed["receipt"]["external_id"]
        self.assertIn(draft_id, self.ledger.executor_registry.drafts)
        self.ledger.undo(draft_action["action_id"], user_id="u1", now=T0 + timedelta(minutes=2))
        self.assertNotIn(draft_id, self.ledger.executor_registry.drafts)

    def test_tier_l_file_and_log_executors(self):
        file_act = self.ledger.propose_action(
            "u1",
            type="packet.hearing_checklist",
            tier="L",
            payload={"kind": "hearing_checklist", "lang": "en", "fact_count": 2},
            preview="Save hearing checklist PDF",
            now=T0,
        )
        res_file = self.ledger.decide(
            file_act["action_id"], "approve", plan_hash=file_act["plan_hash"], user_id="u1", now=T0
        )
        self.assertEqual(res_file["receipt"]["executor"], "local_file")
        self.assertTrue(res_file["receipt"]["external_id"].startswith("file_"))
        self.assertIn(res_file["receipt"]["external_id"], self.ledger.executor_registry.local_files)
        self.ledger.undo(file_act["action_id"], user_id="u1", now=T0 + timedelta(minutes=1))
        self.assertNotIn(res_file["receipt"]["external_id"], self.ledger.executor_registry.local_files)

        log_act = self.ledger.propose_action(
            "u1",
            type="log.append",
            tier="A",
            payload={"kind": "heat_log", "temperature_f": 54},
            preview="Log 54F indoor temp",
            now=T0,
        )
        res_log = self.ledger.decide(
            log_act["action_id"], "approve", plan_hash=log_act["plan_hash"], user_id="u1", now=T0
        )
        self.assertEqual(res_log["receipt"]["executor"], "local_log")
        self.assertEqual(len(self.ledger.executor_registry.logs), 1)
        self.ledger.undo(log_act["action_id"], user_id="u1", now=T0 + timedelta(minutes=1))
        self.assertEqual(len(self.ledger.executor_registry.logs), 0)

    def test_mcp_card_nonces_and_card_decide_guards(self):
        a_approve = self._propose(payload={"hearing_on": "2027-01-19"}, preview="Approve me", now=T0)
        a_reject = self._propose(payload={"hearing_on": "2027-01-26"}, preview="Reject me", now=T0)
        a_expire = self._propose(payload={"hearing_on": "2027-02-02"}, preview="Expire me", now=T0)

        meta_res = self.ledger.list_pending_approvals("u1", include_card_meta=True, now=T0)
        self.assertEqual(len(meta_res["actions"]), 3)
        nonces = meta_res["_meta"]["card_nonces"]
        self.assertEqual(set(nonces.keys()), {a_approve["action_id"], a_reject["action_id"], a_expire["action_id"]})

        # Edit and grants are forbidden on MCP cards
        with self.assertRaises(PermissionError):
            self.ledger.card_decide(
                a_approve["action_id"],
                "edit",
                card_nonce=nonces[a_approve["action_id"]],
                user_id="u1",
                now=T0,
            )

        # Wrong user or wrong action_id is rejected without consuming nonce
        with self.assertRaises(PermissionError):
            self.ledger.card_decide(
                a_approve["action_id"],
                "approve",
                card_nonce=nonces[a_approve["action_id"]],
                user_id="u2",
                now=T0,
            )
        with self.assertRaises(PermissionError):
            self.ledger.card_decide(
                a_reject["action_id"],
                "approve",
                card_nonce=nonces[a_approve["action_id"]],
                user_id="u1",
                now=T0,
            )

        # Approve happy path
        approved = self.ledger.card_decide(
            a_approve["action_id"],
            "approve",
            card_nonce=nonces[a_approve["action_id"]],
            user_id="u1",
            now=T0 + timedelta(minutes=1),
        )
        self.assertEqual(approved["status"], "executed")

        # Replay of used nonce fails with PermissionError
        with self.assertRaises(PermissionError):
            self.ledger.card_decide(
                a_approve["action_id"],
                "approve",
                card_nonce=nonces[a_approve["action_id"]],
                user_id="u1",
                now=T0 + timedelta(minutes=2),
            )

        # Reject happy path
        rejected = self.ledger.card_decide(
            a_reject["action_id"],
            "reject",
            card_nonce=nonces[a_reject["action_id"]],
            user_id="u1",
            now=T0 + timedelta(minutes=2),
        )
        self.assertEqual(rejected["status"], "rejected")

        # Expired nonce raises TimeoutError
        with self.assertRaises(TimeoutError):
            self.ledger.card_decide(
                a_expire["action_id"],
                "approve",
                card_nonce=nonces[a_expire["action_id"]],
                user_id="u1",
                now=T0 + timedelta(minutes=16),
            )

    def test_deep_agents_thread_resume_hook_and_payload(self):
        seen: list[tuple[str, dict]] = []
        self.ledger.register_resume_handler(lambda tid, act: seen.append((tid, act)))

        a1 = self._propose(thread_id="thr_1", payload={"hearing_on": "2027-01-19"}, now=T0)
        a2 = self._propose(thread_id="thr_2", payload={"hearing_on": "2027-01-26"}, now=T0)

        ex = self.ledger.decide(a1["action_id"], "approve", plan_hash=a1["plan_hash"], user_id="u1", now=T0)
        rj = self.ledger.decide(a2["action_id"], "reject", plan_hash=a2["plan_hash"], user_id="u1", now=T0)

        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][0], "thr_1")
        self.assertEqual(seen[0][1]["status"], "executed")
        self.assertEqual(seen[1][0], "thr_2")
        self.assertEqual(seen[1][1]["status"], "rejected")

        all_resumes = self.ledger.list_thread_resumes()
        self.assertEqual(len(all_resumes), 2)
        thr1_resumes = self.ledger.list_thread_resumes("thr_1")
        self.assertEqual(len(thr1_resumes), 1)
        self.assertEqual(thr1_resumes[0]["receipt"], ex["receipt"])

        payload = build_interrupt_resume_payload(ex)
        self.assertEqual(
            payload,
            {
                "thread_id": "thr_1",
                "action_id": a1["action_id"],
                "status": "executed",
                "receipt": ex["receipt"],
            },
        )
        self.assertEqual(build_interrupt_resume_payload(rj)["receipt"], None)

    def test_service_card_decide_end_to_end(self):
        uid = "svc_card_user_1"
        action = service.propose_action(
            uid,
            type="calendar.create_event",
            tier="A",
            payload={"hearing_on": "2027-03-10"},
            preview="Add OATH reminder via service",
        )
        pending_meta = service.list_pending_approvals(uid, include_card_meta=True)
        self.assertTrue(any(a["action_id"] == action["action_id"] for a in pending_meta["actions"]))
        nonce = pending_meta["_meta"]["card_nonces"][action["action_id"]]

        decided = service.card_decide(action["action_id"], "approve", card_nonce=nonce, user_id=uid)
        self.assertEqual(decided["status"], "executed")
        self.assertTrue(decided["receipt"]["ok"])
        with self.assertRaises(PermissionError):
            service.card_decide(action["action_id"], "approve", card_nonce=nonce, user_id=uid)

    # ---- Milestone 4: CI architectural invariants & end-to-end Track A v1 flow ----

    def test_only_ledger_imports_ledger_executors(self):
        deadlines_dir = Path(__file__).resolve().parent
        excluded = {"ledger.py", "ledger_executors.py"}
        scanned: list[str] = []
        violations: list[str] = []

        def _targets_ledger_executors(name: str | None) -> bool:
            if not name:
                return False
            parts = name.split(".")
            return "ledger_executors" in parts

        for py_path in sorted(deadlines_dir.rglob("*.py")):
            if py_path.name in excluded or py_path.name.startswith("test_"):
                continue
            scanned.append(py_path.name)
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if _targets_ledger_executors(alias.name):
                            violations.append(f"{py_path.name}:{node.lineno} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    if _targets_ledger_executors(node.module) or any(
                        _targets_ledger_executors(alias.name) for alias in node.names
                    ):
                        violations.append(f"{py_path.name}:{node.lineno} imports from {node.module}")

        self.assertIn("service.py", scanned)
        self.assertIn("cards_render.py", scanned)
        self.assertEqual(violations, [])

    def test_track_a_modules_require_no_third_party_packages(self):
        deadlines_dir = Path(__file__).resolve().parent
        stdlib_names = getattr(sys, "stdlib_module_names", frozenset()) | {"__future__"}
        sibling_names = {p.stem for p in deadlines_dir.glob("*.py")}
        track_a_files = ("ledger.py", "ledger_executors.py", "cards_render.py", "service.py")

        def _walk_top_level(stmts: list[ast.stmt]) -> list[ast.stmt]:
            found: list[ast.stmt] = []
            for stmt in stmts:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                found.append(stmt)
                for attr in ("body", "orelse", "finalbody"):
                    child = getattr(stmt, attr, None)
                    if isinstance(child, list):
                        found.extend(_walk_top_level(child))
                for handler in getattr(stmt, "handlers", []) or []:
                    found.extend(_walk_top_level(handler.body))
            return found

        violations: list[str] = []
        for filename in track_a_files:
            py_path = deadlines_dir / filename
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for stmt in _walk_top_level(tree.body):
                if isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        top = alias.name.split(".")[0]
                        is_deadlines = alias.name == "modules.deadlines" or alias.name.startswith("modules.deadlines.")
                        if top not in stdlib_names and top not in sibling_names and top != "foundation" and not is_deadlines:
                            violations.append(f"{filename}:{stmt.lineno} import {alias.name}")
                elif isinstance(stmt, ast.ImportFrom):
                    if stmt.level > 0:
                        if stmt.level != 1:
                            violations.append(f"{filename}:{stmt.lineno} unexpected relative level {stmt.level}")
                        continue
                    mod = stmt.module or ""
                    top = mod.split(".")[0]
                    is_deadlines = mod == "modules.deadlines" or mod.startswith("modules.deadlines.")
                    if top not in stdlib_names and top not in sibling_names and top != "foundation" and not is_deadlines:
                        violations.append(f"{filename}:{stmt.lineno} from {mod} import ...")

        self.assertEqual(violations, [])

    def test_end_to_end_summons_verified_grant_undo_autopause_and_card_decide(self):
        uid = f"e2e_user_{uuid.uuid4().hex[:8]}"
        hearing_1 = (date.today() + timedelta(days=20)).isoformat()
        hearing_2 = (date.today() + timedelta(days=25)).isoformat()
        hearing_3 = (date.today() + timedelta(days=30)).isoformat()

        # 1. User creates standing permission for calendar.create_event in hearings scope
        grant = service.create_grant(
            uid,
            "calendar.create_event",
            {"kind": "calendar", "id": "hearings"},
        )
        self.assertEqual(grant["action_type"], "calendar.create_event")
        self.assertEqual(grant["scope"], {"kind": "calendar", "id": "hearings"})

        # 2. First verified summons -> auto-executes -> real cal_ event + done_for_you card -> undo deletes it
        act1 = service.on_report_verified(
            {
                "kind": "summons",
                "user_id": uid,
                "report_id": f"rep_{uid}_1",
                "verification_id": f"ver_{uid}_1",
                "summons_number": "012345678X",
                "hearing_date": hearing_1,
            }
        )
        self.assertIsNotNone(act1)
        self.assertEqual(act1["status"], "executed")
        self.assertEqual(act1["grant_id"], grant["grant_id"])
        cal_id_1 = act1["receipt"]["external_id"]
        self.assertTrue(cal_id_1.startswith("cal_"))
        self.assertIn(cal_id_1, DEFAULT_LEDGER.executor_registry.calendar_events)

        done_cards = [
            e["payload"]
            for e in DEFAULT_LEDGER.list_events("card.ready")
            if e["payload"].get("kind") == "done_for_you"
            and act1["action_id"] in e["payload"].get("action_ids", [])
        ]
        self.assertEqual(len(done_cards), 1)

        undone1 = service.undo(act1["action_id"], user_id=uid)
        self.assertEqual(undone1["status"], "undone")
        self.assertTrue(undone1["undo_receipt"]["deleted"])
        self.assertNotIn(cal_id_1, DEFAULT_LEDGER.executor_registry.calendar_events)

        # 3. Second verified summons -> auto-executes -> undo triggers 2-undos-in-7-days auto-pause
        act2 = service.on_report_verified(
            {
                "kind": "summons",
                "user_id": uid,
                "report_id": f"rep_{uid}_2",
                "verification_id": f"ver_{uid}_2",
                "summons_number": "012345678X",
                "hearing_date": hearing_2,
            }
        )
        self.assertIsNotNone(act2)
        self.assertEqual(act2["status"], "executed")
        cal_id_2 = act2["receipt"]["external_id"]
        self.assertTrue(cal_id_2.startswith("cal_"))
        self.assertIn(cal_id_2, DEFAULT_LEDGER.executor_registry.calendar_events)

        undone2 = service.undo(act2["action_id"], user_id=uid)
        self.assertEqual(undone2["status"], "undone")
        self.assertNotIn(cal_id_2, DEFAULT_LEDGER.executor_registry.calendar_events)

        grants = service.list_grants(uid)
        self.assertEqual(len(grants), 1)
        self.assertIsNotNone(grants[0]["paused_at"])
        paused_events = [
            e["payload"]
            for e in DEFAULT_LEDGER.list_events("grant.changed")
            if e["payload"].get("grant_id") == grant["grant_id"] and e["payload"].get("change") == "paused"
        ]
        self.assertEqual(len(paused_events), 1)

        # 4. Third verified summons -> falls back to proposed -> card nonce + fallback + card_decide + replay guard
        act3 = service.on_report_verified(
            {
                "kind": "summons",
                "user_id": uid,
                "report_id": f"rep_{uid}_3",
                "verification_id": f"ver_{uid}_3",
                "summons_number": "012345678X",
                "hearing_date": hearing_3,
            }
        )
        self.assertIsNotNone(act3)
        self.assertEqual(act3["status"], "proposed")

        pending_meta = service.list_pending_approvals(uid, include_card_meta=True)
        self.assertEqual([a["action_id"] for a in pending_meta["actions"]], [act3["action_id"]])
        nonce = pending_meta["_meta"]["card_nonces"][act3["action_id"]]

        fallback = approval_text_fallback(pending_meta, as_of="2026-12-06T12:00:00Z")
        self.assertIn("Unofficial summary of public records", fallback)
        self.assertIn(act3["action_id"], fallback)
        self.assertIn("******678X", fallback)
        self.assertNotIn("012345678X", fallback)
        self.assertNotIn(nonce, fallback)
        self.assertNotIn("_meta", fallback)

        decided = service.card_decide(act3["action_id"], "approve", card_nonce=nonce, user_id=uid)
        self.assertEqual(decided["status"], "executed")
        self.assertTrue(decided["receipt"]["ok"])
        cal_id_3 = decided["receipt"]["external_id"]
        self.assertTrue(cal_id_3.startswith("cal_"))
        self.assertIn(cal_id_3, DEFAULT_LEDGER.executor_registry.calendar_events)

        with self.assertRaises(PermissionError):
            service.card_decide(act3["action_id"], "approve", card_nonce=nonce, user_id=uid)

    # ---- Security audit regression tests ----

    def test_undo_and_revoke_require_server_side_ownership(self):
        act = self._propose(user_id="u1", now=T0)
        executed = self.ledger.decide(act["action_id"], "approve", plan_hash=act["plan_hash"], user_id="u1", now=T0)
        cal_id = executed["receipt"]["external_id"]
        self.assertIn(cal_id, self.ledger.executor_registry.calendar_events)

        # Missing or empty user_id -> PermissionError
        with self.assertRaises(PermissionError):
            self.ledger.undo(act["action_id"], user_id="", now=T0 + timedelta(minutes=1))

        # Wrong user -> PermissionError, action remains executed and calendar event remains intact
        with self.assertRaises(PermissionError):
            self.ledger.undo(act["action_id"], user_id="u2", now=T0 + timedelta(minutes=1))
        self.assertEqual(self.ledger.get_action(act["action_id"])["status"], "executed")
        self.assertIn(cal_id, self.ledger.executor_registry.calendar_events)

        # Owner succeeds
        undone = self.ledger.undo(act["action_id"], user_id="u1", now=T0 + timedelta(minutes=2))
        self.assertEqual(undone["status"], "undone")
        self.assertNotIn(cal_id, self.ledger.executor_registry.calendar_events)

        # Grant revocation also rejects wrong owner
        grant = self.ledger.create_grant("u1", "calendar.create_event", {}, {}, now=T0)
        with self.assertRaises(PermissionError):
            self.ledger.revoke_grant(grant["grant_id"], user_id="u2", now=T0 + timedelta(minutes=1))
        self.assertIsNone(self.ledger.get_grant(grant["grant_id"])["revoked_at"])
        revoked = self.ledger.revoke_grant(grant["grant_id"], user_id="u1", now=T0 + timedelta(minutes=2))
        self.assertIsNotNone(revoked["revoked_at"])

    def test_expired_identical_proposal_never_reuses_cached_receipt(self):
        a1 = self._propose(user_id="u1", now=T0)
        self.ledger.decide(a1["action_id"], "approve", plan_hash=a1["plan_hash"], user_id="u1", now=T0 + timedelta(minutes=1))
        self.assertIn(a1["plan_hash"], self.ledger.receipts_by_hash)

        # Identical proposal created later with the exact same plan_hash
        a2 = self._propose(user_id="u1", now=T0 + timedelta(minutes=2))
        self.assertEqual(a2["plan_hash"], a1["plan_hash"])

        # After a2's 15-minute TTL expires, approving a2 MUST raise TimeoutError (not reuse a1's receipt)
        with self.assertRaises(TimeoutError):
            self.ledger.decide(
                a2["action_id"],
                "approve",
                plan_hash=a2["plan_hash"],
                user_id="u1",
                now=T0 + timedelta(minutes=20),
            )
        self.assertEqual(self.ledger.get_action(a2["action_id"])["status"], "expired")

    def test_undo_invalidates_cached_receipt_so_fresh_proposal_executes(self):
        a1 = self._propose(user_id="u1", now=T0)
        ex1 = self.ledger.decide(a1["action_id"], "approve", plan_hash=a1["plan_hash"], user_id="u1", now=T0)
        cal_id_1 = ex1["receipt"]["external_id"]
        self.assertIn(a1["plan_hash"], self.ledger.receipts_by_hash)

        # Undo must remove the cached receipt from receipts_by_hash
        self.ledger.undo(a1["action_id"], user_id="u1", now=T0 + timedelta(minutes=1))
        self.assertNotIn(a1["plan_hash"], self.ledger.receipts_by_hash)
        self.assertNotIn(cal_id_1, self.ledger.executor_registry.calendar_events)

        # Re-approving the undone action is rejected
        with self.assertRaises(ValueError):
            self.ledger.decide(a1["action_id"], "approve", plan_hash=a1["plan_hash"], user_id="u1", now=T0 + timedelta(minutes=2))

        # A new identical proposal actually runs the executor fresh and creates a new event
        a2 = self._propose(user_id="u1", now=T0 + timedelta(minutes=2))
        self.assertEqual(a2["plan_hash"], a1["plan_hash"])
        ex2 = self.ledger.decide(a2["action_id"], "approve", plan_hash=a2["plan_hash"], user_id="u1", now=T0 + timedelta(minutes=3))
        cal_id_2 = ex2["receipt"]["external_id"]
        self.assertNotEqual(cal_id_2, cal_id_1)
        self.assertIn(cal_id_2, self.ledger.executor_registry.calendar_events)

    def test_concurrent_approvals_never_double_execute(self):
        entered = threading.Event()
        release = threading.Event()
        exec_calls = []
        exec_lock = threading.Lock()

        def slow_executor(action):
            with exec_lock:
                exec_calls.append(action["action_id"])
            entered.set()
            release.wait(timeout=5.0)
            return {"ok": True, "executor": "slow_test", "external_id": f"ext_{len(exec_calls)}"}

        with InMemoryLedger(executor=slow_executor) as race_ledger:
            # Case 1: Two threads race on the SAME action_id
            a1 = race_ledger.propose_action(
                "u1",
                type="calendar.create_event",
                tier="A",
                payload={"hearing_on": "2027-01-19"},
                preview="Race same action",
                now=T0,
            )
            results: list[dict] = []
            errors: list[Exception] = []

            def worker(action_id, plan_hash):
                try:
                    results.append(
                        race_ledger.decide(action_id, "approve", plan_hash=plan_hash, user_id="u1", now=T0)
                    )
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=worker, args=(a1["action_id"], a1["plan_hash"]))
            t1.start()
            self.assertTrue(entered.wait(timeout=5.0))

            # Second thread arrives while first is mid-execution
            t2 = threading.Thread(target=worker, args=(a1["action_id"], a1["plan_hash"]))
            t2.start()
            t2.join(timeout=5.0)

            # Case 2: Distinct action_id with IDENTICAL plan_hash arriving while first is mid-execution
            a2 = race_ledger.propose_action(
                "u1",
                type="calendar.create_event",
                tier="A",
                payload={"hearing_on": "2027-01-19"},
                preview="Race same action",
                now=T0,
            )
            self.assertEqual(a2["plan_hash"], a1["plan_hash"])
            t3 = threading.Thread(target=worker, args=(a2["action_id"], a2["plan_hash"]))
            t3.start()
            t3.join(timeout=5.0)

            release.set()
            t1.join(timeout=5.0)

            self.assertEqual(len(exec_calls), 1)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["status"], "executed")
            self.assertEqual(len(errors), 2)
            self.assertTrue(all(isinstance(err, ValueError) for err in errors))

    def test_pdf_packet_proposal_includes_material_facts_in_preview_and_card(self):
        cards = []
        self.ledger.subscribe("card.ready", cards.append)
        action = self.ledger.propose_action(
            "u1",
            type="packet.hearing_checklist",
            tier="L",
            payload={
                "kind": "hearing_checklist",
                "lang": "en",
                "fact_count": 1,
                "filename": "hearing_checklist.pdf",
                "format": "pdf",
                "pdf_sha256": "abcdef0123456789fedcba",
                "facts": [
                    {
                        "source": "jz4z-kudi",
                        "fetched_at": "2026-12-06T12:00:00Z",
                        "respondent_last_name": "SHOULD_NOT_LEAK",
                        "value": {
                            "hearing_on": "2027-01-19",
                            "prep_by": "2027-01-12",
                            "summons_number": "012345678X",
                        },
                    }
                ],
            },
            preview="Build Hearing checklist PDF (1 cited facts). Unofficial summary of public records.",
            now=T0,
        )
        self.assertIn("Material facts:", action["preview"])
        self.assertIn("jz4z-kudi", action["preview"])
        self.assertIn("2027-01-19", action["preview"])
        self.assertIn("2027-01-12", action["preview"])
        self.assertIn("******678X", action["preview"])
        self.assertIn("abcdef012345", action["preview"])
        self.assertNotIn("012345678X", action["preview"])
        self.assertNotIn("SHOULD_NOT_LEAK", action["preview"])

        self.assertTrue(cards)
        latest_card = cards[-1]
        self.assertEqual(len(latest_card["facts"]), 1)
        self.assertNotIn("SHOULD_NOT_LEAK", str(latest_card["facts"]))
        self.assertNotIn("012345678X", str(latest_card["facts"]))


if __name__ == "__main__":
    unittest.main()
