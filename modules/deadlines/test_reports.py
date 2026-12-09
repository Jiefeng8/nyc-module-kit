"""Report resolver, ledger replay, and loopback demo regressions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import demo
import ledger
import playbooks
import service


REPORT_CLOCK = datetime(2027, 7, 20, 18, tzinfo=timezone.utc)


def saved_report(user_id, now, *, report_id="rep_1", verification_id="ver_1",
                 hearing_date="2027-07-20T16:30:00", claimed_day=None, as_of=None):
    as_of = as_of or now - timedelta(hours=1)
    row = {
        "ticket_number": "012345678X",
        "hearing_date": hearing_date,
        "hearing_status": "NEW ISSUANCE",
        "hearing_result": "NONE",
    }
    report = {
        "report_id": report_id, "kind": "summons", "user_id": user_id,
        "subject_key": {"type": "summons_number", "value": row["ticket_number"]},
        "claim": {"field": "hearing_date", "value": claimed_day or hearing_date[:10]},
    }
    verification = service.verify_summons(report, {
        "oath_rows": [row], "as_of": as_of.isoformat(), "now": now.isoformat(),
    })
    report["state"] = verification["result"]
    verification["verification_id"] = verification_id
    hearing = {
        "origin": "official_nyc_open_data", "dataset_id": "jz4z-kudi",
        "as_of": as_of.isoformat(), "row": row,
    }
    return {"report": report, "verification": verification, "hearing": hearing}


def report_event(record):
    report, verification = record["report"], record["verification"]
    return {
        "kind": report["kind"], "subject_key": report["subject_key"],
        **{key: verification[key] for key in ("report_id", "verification_id", "check_id", "official_status")},
    }


class ReportHandlerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = self.enterContext(closing(ledger.InMemoryLedger()))

    def verified(self, record, *, now=REPORT_CLOCK, **event_values):
        return service.on_report_verified(
            {**report_event(record), **event_values}, ledger_instance=self.ledger,
            now=now, report_resolver=lambda _rid, _vid: record,
        )

    def test_reminder_uses_trusted_owner_and_applies_grant_and_undo_at_same_clock(self):
        record = saved_report("u1", REPORT_CLOCK)
        grant = self.ledger.create_grant("u1", "calendar.create_event", {"kind": "calendar", "id": "hearings"},
                                         now=REPORT_CLOCK)
        action = self.verified(record, user_id="attacker", hearing_date="2027-12-25", event_start="2027-12-25",
                               scope={"kind": "different_calendar"})
        self.assertEqual(action["user_id"], "u1")
        self.assertEqual(action["grant_id"], grant["grant_id"])
        self.assertEqual(action["status"], "executed")
        self.assertEqual(action["tier"], "A")
        self.assertEqual(action["type"], "calendar.create_event")
        self.assertEqual(action["payload"]["due_on"], "2027-07-20")
        self.assertEqual(action["payload"]["prep_by"], "2027-07-13")
        self.assertIn("******678X", action["preview"])
        self.assertNotIn("012345678X", str(action))
        details = self.ledger.executor_registry.calendar_events[action["receipt"]["external_id"]]["details"]
        self.assertEqual(details["event_start"], "2027-07-20T20:30:00Z")
        self.assertFalse(details["all_day"])
        undone = self.ledger.undo(action["action_id"], user_id="u1", now=REPORT_CLOCK + timedelta(minutes=1))
        self.assertEqual(undone["status"], "undone")

    def test_outside_ai_never_uses_matching_grant(self):
        self.ledger.create_grant("u1", "calendar.create_event", {"kind": "calendar", "id": "hearings"},
                                 now=REPORT_CLOCK)
        for field, value in (("origin", "outside_ai"), ("proposed_by", "outside_ai"), ("channel", "mcp")):
            with self.subTest(field=field):
                record = saved_report("u1", REPORT_CLOCK, report_id=f"rep_{field}")
                record["report"][field] = value
                action = self.verified(record, proposed_by="module")
                self.assertEqual(action["proposed_by"], "outside_ai")
                self.assertEqual(action["status"], "proposed")
                self.assertIsNone(action["grant_id"])

    def test_requires_matching_event_signals_and_trusted_row(self):
        record = saved_report("u1", REPORT_CLOCK)
        for key, value in (
            ("check_id", "other.check@1"), ("official_status", "disagrees"), ("state", "contradicted"),
            ("result", "unverifiable"), ("subject_key", {"type": "bbl", "value": "3012340001"}),
            ("report_id", "rep_other"), ("verification_id", "ver_other"), ("kind", "no_heat"),
        ):
            with self.subTest(event_field=key):
                self.assertIsNone(self.verified(record, **{key: value}))
        self.assertIsNone(service.on_report_verified(report_event(record), ledger_instance=self.ledger,
                                                     now=REPORT_CLOCK))
        for section, key, value in (
            ("hearing", "origin", "synthetic"), ("hearing", "dataset_id", "untrusted"),
            ("verification", "sources", []), ("verification", "ran_at", "2027-07-21T00:00:00Z"),
            ("report", "user_id", ""),
        ):
            with self.subTest(resolved_field=key):
                with patch.dict(record[section], {key: value}):
                    self.assertIsNone(self.verified(record))
        row = record["hearing"]["row"]
        for key, value in (("hearing_date", "2027-07-21"), ("ticket_number", "112345678X"),
                           ("hearing_status", None), ("hearing_status", "HEARING COMPLETED"),
                           ("hearing_result", "DISMISSED")):
            with self.subTest(row_field=key, value=value):
                with patch.dict(row, {key: value}):
                    self.assertIsNone(self.verified(record))
        citation = record["verification"]["sources"][0]
        for key, value in (("row_ref", "****987X"), ("as_of", "2027-07-20T16:59:00Z")):
            with self.subTest(citation_field=key):
                with patch.dict(citation, {key: value}):
                    self.assertIsNone(self.verified(record))
        self.assertEqual(self.ledger.actions, {})

    def test_rescheduled_hearing_can_retain_a_previous_default_result(self):
        record = saved_report("u1", REPORT_CLOCK)
        row = record["hearing"]["row"]
        row["hearing_result"] = "DEFAULTED"
        self.assertIsNone(self.verified(record))
        row["hearing_status"] = "RESCHEDULED"
        self.assertIsNotNone(self.verified(record))

    def test_snapshot_expires_from_source_time_even_with_recent_verification(self):
        recorded_at = REPORT_CLOCK - timedelta(minutes=1)
        limit = REPORT_CLOCK - timedelta(hours=48)
        record = saved_report("u1", recorded_at, as_of=limit)
        self.assertIsNone(self.verified(record, now=REPORT_CLOCK + timedelta(seconds=1)))
        self.assertIsNotNone(self.verified(record))

    def test_later_same_day_hearing_matches_nyc_instant_in_summer_and_winter(self):
        examples = (
            (REPORT_CLOCK, "2027-07-20T16:30:00", "2027-07-20T20:30:00Z"),
            (datetime(2027, 1, 20, 18, tzinfo=timezone.utc), "2027-01-20T16:30:00", "2027-01-20T21:30:00Z"),
        )
        for clock, hearing_date, expected in examples:
            for zone in (playbooks.NEW_YORK, None):
                with self.subTest(hearing=hearing_date, zone=zone), patch.object(playbooks, "NEW_YORK", zone):
                    record = saved_report("u1", clock, hearing_date=hearing_date)
                    action = self.verified(record, now=clock)
                    self.assertEqual(action["status"], "proposed")
                    self.assertEqual(action["payload"]["event_start"], expected)
                    self.assertFalse(action["payload"]["all_day"])
                    self.assertIsNone(self.verified(record, now=datetime.fromisoformat(expected)))

    def test_dst_transition_rejects_ambiguous_and_nonexistent_nyc_times(self):
        for hearing_date in ("2027-03-14T02:30:00", "2027-11-07T01:30:00"):
            for zone in (playbooks.NEW_YORK, None):
                with self.subTest(hearing=hearing_date, zone=zone), patch.object(playbooks, "NEW_YORK", zone):
                    clock = datetime.fromisoformat(hearing_date[:10]).replace(tzinfo=timezone.utc)
                    self.assertIsNone(self.verified(saved_report("u1", clock, hearing_date=hearing_date), now=clock))

    def test_date_and_midnight_placeholder_are_all_day_until_nyc_day_ends(self):
        record_day = "2027-07-20"
        clock = datetime(2027, 7, 21, 3, 59, tzinfo=timezone.utc)
        with patch.object(playbooks, "NEW_YORK", None):
            first = self.verified(saved_report("u1", clock, hearing_date=record_day), now=clock)
            record = saved_report("u1", clock, hearing_date=f"{record_day}T00:00:00.000")
            second = self.verified(record, now=clock)
            self.assertEqual(second["action_id"], first["action_id"])
            self.assertTrue(second["payload"]["all_day"])
            self.assertNotIn("event_start", second["payload"])
            self.assertIsNone(self.verified(record, now=clock + timedelta(minutes=1)))

    def test_concurrent_rechecks_share_one_proposal_and_grant_use(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "ledger.sqlite3"
            with closing(ledger.SQLiteLedger(path)) as first, closing(ledger.SQLiteLedger(path)) as second:
                grant = first.create_grant("u1", "calendar.create_event", {"kind": "calendar", "id": "hearings"},
                                           now=REPORT_CLOCK)
                barrier = Barrier(2)

                def propose(connection, verification_id):
                    record = saved_report("u1", REPORT_CLOCK, verification_id=verification_id)
                    barrier.wait(timeout=5)
                    return service.on_report_verified(
                        report_event(record), ledger_instance=connection, now=REPORT_CLOCK,
                        report_resolver=lambda _rid, _vid: record,
                    )

                with ThreadPoolExecutor(max_workers=2) as pool:
                    a = pool.submit(propose, first, "ver_a")
                    b = pool.submit(propose, second, "ver_b")
                    self.assertEqual(a.result()["action_id"], b.result()["action_id"])
                self.assertEqual(len(first.actions), 1)
                self.assertEqual(first.get_grant(grant["grant_id"])["uses"], 1)
                self.assertEqual(len(first.list_events("action.executed")), 1)

    def test_reminder_identity_is_scoped_to_owner_and_hearing(self):
        first = self.verified(saved_report("u1", REPORT_CLOCK))
        second = self.verified(saved_report("u2", REPORT_CLOCK))
        changed = self.verified(saved_report("u1", REPORT_CLOCK, hearing_date="2027-07-21"))
        self.assertEqual(len({first["action_id"], second["action_id"], changed["action_id"]}), 3)
        self.assertEqual(second["user_id"], "u2")

    def test_contradiction_has_only_safe_facts_and_owner_scoped_card(self):
        def contradicted(record, **event_values):
            return service.on_report_contradicted(
                {**report_event(record), **event_values}, ledger_instance=self.ledger,
                now=REPORT_CLOCK, report_resolver=lambda _rid, _vid: record,
            )

        record = saved_report("u1", REPORT_CLOCK, claimed_day="2027-07-19")
        record["verification"]["sources"][0].update(
            name="<script>PRIVATE_NAME</script>", nested={"unknown_field": "012345678X"},
            respondent_notes="PRIVATE_NOTE", url="https://bad.example",
        )
        record["verification"]["sources"].append({"dataset_id": "foreign", "description": "PRIVATE_SOURCE"})
        record["hearing"]["row"]["respondent_first_name"] = "PRIVATE_RESPONDENT"
        self.assertIsNone(contradicted(record, official_status="agrees"))
        event = contradicted(record, user_id="attacker", sources=[{"name": "PRIVATE_EVENT"}])
        self.assertEqual(event["topic"], "card.ready")
        card = event["payload"]
        self.assertEqual(card["user_id"], "u1")
        self.assertEqual(card["kind"], "report")
        self.assertIn("******678X", card["title"])
        self.assertIn("unofficial summary of public records", card["title"])
        self.assertEqual(card["facts"], [{
            "name": "OATH Hearings Division Case Status", "dataset_id": "jz4z-kudi",
            "row_ref": "****678X", "as_of": "2027-07-20T17:00:00+00:00",
        }])
        self.assertEqual(card["action_ids"], [])
        self.assertNotIn("PRIVATE_", str(card))
        self.assertNotIn("012345678X", str(card))
        self.assertEqual(contradicted(record), event)
        other = contradicted(saved_report("u2", REPORT_CLOCK, claimed_day="2027-07-19"))
        self.assertNotEqual(other["event_id"], event["event_id"])
        self.assertEqual(other["payload"]["user_id"], "u2")
        self.assertEqual(len(self.ledger.list_events("card.ready")), 2)
        self.assertEqual(self.ledger.actions, {})


class DemoReportActionTests(unittest.TestCase):
    def test_loopback_demo_proposes_approves_and_executes_real_reminder(self):
        with closing(ledger.SQLiteLedger()) as store:
            app = demo.Demo(store)
            with HTTPServer(("127.0.0.1", 0), demo.handler_for(app)) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                self.addCleanup(thread.join, 5)
                try:
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                        def post(command, **fields):
                            client.request("POST", "/", urlencode({"csrf": app.token, "command": command, **fields}))
                            response = client.getresponse()
                            self.assertEqual(response.status, 303, response.read().decode())

                        post("submit", day=app.report["claim"]["hearing_date"])
                        post("reminder")
                        action = app.action("reminder")
                        self.assertEqual(action["status"], "proposed")
                        self.assertTrue(action["payload"]["evidence"][0]["replayed"])
                        self.assertIsNone(service.on_report_verified(
                            report_event(app.resolve_report(app.submitted_report["report_id"],
                                                            app.verification["verification_id"])),
                            ledger_instance=store, now=app.clock, report_resolver=app.resolve_report,
                        ))
                        post("approve-reminder", action=action["action_id"], hash=action["plan_hash"])
                        executed = app.action("reminder")
                        self.assertEqual(executed["status"], "executed")
                        details = store.executor_registry.calendar_events[executed["receipt"]["external_id"]]["details"]
                        self.assertTrue(details["all_day"])
                        self.assertNotIn("event_start", details)

                        post("checklist")
                        checklist = app.action("checklist")
                        post("approve-checklist", action=checklist["action_id"], hash=checklist["plan_hash"])
                        client.request("GET", "/checklist.pdf")
                        response = client.getresponse()
                        self.assertEqual(response.status, 200)
                        self.assertTrue(response.read().startswith(b"%PDF"))
                finally:
                    server.shutdown()
