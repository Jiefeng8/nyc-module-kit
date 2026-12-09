"""Tests for shared deadlines module contracts: service.py, schemas.py, and manifest.json."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

MODULE_DIR = Path(__file__).resolve().parent
ROOT_DIR = MODULE_DIR.parents[1]
if str(MODULE_DIR) not in sys.path:
    sys.path.insert(0, str(MODULE_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from foundation import manifest as manifest_validator
import collect_oath
import ledger
import playbooks
import schemas
import service


class ManifestAndSchemasContractTests(unittest.TestCase):
    def test_manifest_validates_and_matches_service_exports(self):
        manifest_path = MODULE_DIR / "manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))

        errors, warnings = manifest_validator.validate(data, MODULE_DIR.name)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

        for exposed in data["exposes"]:
            fn_name = exposed["function"]
            self.assertTrue(callable(getattr(service, fn_name, None)), f"missing service.{fn_name}")

        for topic in data["handlers"]:
            self.assertIn(topic, service.handlers)
            self.assertTrue(callable(service.handlers[topic]))

        job_names = {job["name"] for job in service.jobs}
        for declared_job in data["jobs"]:
            self.assertIn(declared_job, job_names)

        for card_spec in data["cards"]:
            name = card_spec["name"]
            self.assertIn(name, service.cards)
            self.assertEqual(service.cards[name]["html"], card_spec["html"])
            self.assertEqual(service.cards[name]["tool"], card_spec["tool"])
            self.assertTrue((MODULE_DIR / card_spec["html"]).is_file())

        self.assertEqual(data["action_levels"]["calendar.create_event"]["level"], 1)
        self.assertFalse(data["action_levels"]["submit_or_pay"]["allowed"])

    def test_schemas_exposes_shared_plan_shapes(self):
        for name in (
            "ReportState",
            "ActionTier",
            "ActionStatus",
            "Fact",
            "Reply",
            "Change",
            "Subscription",
            "Playbook",
            "LayerSpec",
            "Card",
            "Report",
            "Verification",
            "Deadline",
            "Action",
            "Grant",
        ):
            self.assertTrue(hasattr(schemas, name), f"missing schema {name}")


class GoalMatchAndVerifiedHandlerTests(unittest.TestCase):
    def test_on_goal_match_official_freshness_withdrawal_and_consent_filters(self):
        now = "2026-12-10T15:00:00Z"
        change = {
            "change_id": "chg_fresh",
            "dataset_id": "jz4z-kudi",
            "change": "new",
            "observed_at": "2026-12-10T14:00:00Z",
            "fields": {
                "ticket_number": "012345678X",
                "hearing_date": "2027-01-19",
                "hearing_status": "NEW ISSUANCE",
            },
        }
        subscription = {
            "sub_id": "sub_fresh",
            "owner": "u_fresh",
            "goal_id": "goal_fresh",
            "key_type": "bbl",
            "key_value": "1000010001",
            "sensitive": False,
            "consent_at": "2026-12-01T00:00:00Z",
        }
        invalid_changes = (
            {"source_updated_at": "2026-12-01T12:00:00Z"},
            {"source_updated_at": "2026-12-10T16:00:00Z"},
            {"source_updated_at": "not-a-timestamp"},
            {"change_id": "   "},
            {"change": "changed", "changed_fields": "hearing_date"},
            {"ambiguous": True},
            {"fields": {**change["fields"], "ambiguous": True}},
            {"fields": {**change["fields"], "confirmed": False}},
        )
        for override in invalid_changes:
            with self.subTest(change=override):
                self.assertIsNone(service.on_goal_match(
                    {"change": {**change, **override}, "subscription": subscription},
                    ledger_instance=ledger.InMemoryLedger(),
                    now=now,
                ))

        # Even an explicitly non-sensitive, unfamiliar key type is OATH data
        # and needs consent before it can produce a reminder.
        no_consent = {**subscription, "key_type": "boro_block", "consent_at": None}
        self.assertIsNone(service.on_goal_match(
            {"change": change, "subscription": no_consent},
            ledger_instance=ledger.InMemoryLedger(),
            now=now,
        ))

        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(
            os.environ, {"NYC_DEADLINES_DB": str(Path(tmpdir) / "deadlines.sqlite3")}
        ):
            playbooks.withdraw_watch_consent("u_fresh", "1000010001", now="2026-12-09T12:00:00Z")
            # A replayed event carrying the withdrawn consent stays fenced.
            self.assertIsNone(service.on_goal_match(
                {"change": change, "subscription": subscription},
                ledger_instance=ledger.InMemoryLedger(),
                now=now,
            ))
            # A later, explicit renewal is eligible.
            renewed = {**subscription, "consent_at": "2026-12-10T13:00:00Z"}
            self.assertIsNotNone(service.on_goal_match(
                {"change": change, "subscription": renewed},
                ledger_instance=ledger.InMemoryLedger(),
                now=now,
            ))

    def test_on_goal_match_same_day_hearing_time_and_reminder_deduplication(self):
        now = "2026-12-10T15:00:00Z"  # 10:00 in New York
        local_ledger = ledger.InMemoryLedger()
        base_change = {
            "dataset_id": "jz4z-kudi",
            "change": "changed",
            "observed_at": now,
            "changed_fields": ["hearing_date"],
            "fields": {
                "ticket_number": "012345678X",
                "hearing_status": "RESCHEDULED",
            },
        }
        subscription = {
            "sub_id": "sub_same_day",
            "owner": "u_same_day",
            "key_type": "boro_block",
            "key_value": "100001",
            "sensitive": False,
            "consent_at": "2026-12-01T00:00:00Z",
        }
        for hearing_date in ("2026-12-10T09:00:00.000", "2026-12-10T09:59:00.000"):
            with self.subTest(hearing_date=hearing_date):
                self.assertIsNone(service.on_goal_match(
                    {
                        "change": {**base_change, "change_id": "chg_passed", "fields": {
                            **base_change["fields"], "hearing_date": hearing_date,
                        }},
                        "subscription": subscription,
                    },
                    ledger_instance=local_ledger,
                    now=now,
                ))

        future = service.on_goal_match(
            {
                "change": {**base_change, "change_id": "chg_future", "fields": {
                    **base_change["fields"], "hearing_date": "2026-12-10T11:00:00.000",
                }},
                "subscription": subscription,
            },
            ledger_instance=local_ledger,
            now=now,
        )
        replay = service.on_goal_match(
            {
                "change": {**base_change, "change_id": "chg_replay", "fields": {
                    **base_change["fields"], "hearing_date": "2026-12-10T11:00:00.000",
                }},
                "subscription": subscription,
            },
            ledger_instance=local_ledger,
            now=now,
        )
        self.assertIsNotNone(future)
        self.assertEqual(replay, future)
        self.assertEqual(len(local_ledger.actions), 1)

    def test_on_goal_match_ignores_non_oath_and_missing_or_expired_consent(self):
        local_ledger = ledger.InMemoryLedger()
        now = "2026-12-10T15:00:00Z"
        change = {
            "change_id": "chg_1",
            "change": "new",
            "dataset_id": "jz4z-kudi",
            "source_id": "oath-hearings",
            "observed_at": "2026-12-10T12:00:00Z",
            "fields": {"hearing_date": "2027-01-19", "hearing_status": "NEW ISSUANCE"},
        }
        subscription = {"owner": "u1", "key_type": "summons", "consent_at": "2026-12-01T00:00:00Z"}
        for change_override, subscription_override in (
            ({"dataset_id": "erm2-nwe9"}, {}),
            ({"observed_at": "2026-12-07T12:00:00Z"}, {}),
            ({"observed_at": "2026-12-10T16:00:00Z"}, {}),
            ({}, {"consent_at": None}),
            ({}, {"consent_at": "2026-12-10T14:00:00Z"}),
            ({}, {"expires_at": "2026-12-09T00:00:00Z"}),
            ({}, {"key_type": "boro_block", "expires_at": "2026-12-09T00:00:00Z"}),
            ({}, {"active": False}),
            ({}, {"revoked_at": "2026-12-10T14:00:00Z"}),
            ({"fields": {"hearing_date": "2026-12-09", "hearing_status": "NEW ISSUANCE"}}, {}),
            ({"fields": {"hearing_date": "2027-01-19", "hearing_status": "HEARING COMPLETED"}}, {}),
            ({"change": "changed", "changed_fields": ["penalty_imposed"]}, {}),
        ):
            with self.subTest(change=change_override, subscription=subscription_override):
                self.assertIsNone(service.on_goal_match(
                    {"change": {**change, **change_override}, "subscription": {**subscription, **subscription_override}},
                    ledger_instance=local_ledger,
                    now=now,
                ))
        self.assertEqual(local_ledger.actions, {})

    def test_on_goal_match_proposes_and_executes_under_grant_with_redaction(self):
        local_ledger = ledger.InMemoryLedger()
        now = "2026-12-10T15:00:00Z"

        proposed = service.on_goal_match(
            {
                "change": {
                    "change_id": "chg_1",
                    "dataset_id": "jz4z-kudi",
                    "change": "new",
                    "observed_at": now,
                    "fields": {
                        "ticket_number": "012345678X",
                        "hearing_date": "2027-01-19",
                        "hearing_status": "NEW ISSUANCE",
                        "respondent_last_name": "PRIVATE_PERSON",
                    },
                },
                "subscription": {
                    "sub_id": "sub_1",
                    "owner": "u1",
                    "goal_id": "goal_oath_1",
                    "key_type": "summons",
                    "key_value": "012345678X",
                    "sensitive": True,
                    "consent_at": "2026-12-01T00:00:00Z",
                },
            },
            ledger_instance=local_ledger,
            now=now,
        )
        self.assertIsNotNone(proposed)
        self.assertEqual(proposed["tier"], "A")
        self.assertEqual(proposed["type"], "calendar.create_event")
        self.assertEqual(proposed["status"], "proposed")
        self.assertEqual(proposed["goal_id"], "goal_oath_1")
        self.assertEqual(proposed["payload"]["prep_by"], "2027-01-12")
        self.assertIn("******678X", proposed["preview"])
        self.assertNotIn("012345678X", str(proposed))
        self.assertNotIn("PRIVATE_PERSON", str(proposed))

        # Standing grant auto-executes
        grant = local_ledger.create_grant(
            "u2",
            "calendar.create_event",
            {"kind": "calendar", "id": "hearings"},
            tier="A",
            now=datetime.fromisoformat(now),
        )
        match = {
            "change": {
                "change_id": "chg_2",
                "source_id": "oath-hearings",
                "change": "changed",
                "observed_at": now,
                "fields": {
                    "ticket_number": "9988776655", "hearing_date": "2027-02-10",
                    "hearing_status": "RESCHEDULED", "hearing_result": "DEFAULTED",
                },
            },
            "subscription": {
                "sub_id": "sub_2",
                "owner": "u2",
                "key_type": "bbl",
                "key_value": "1000010001",
                "sensitive": True,
                "consent_at": "2026-12-01T00:00:00Z",
            },
        }
        executed = service.on_goal_match(match, ledger_instance=local_ledger, now=now)
        self.assertEqual(executed["status"], "executed")
        self.assertEqual(executed["decided_by"], f"grant:{grant['grant_id']}")
        self.assertNotIn("event_start", executed["payload"])
        self.assertEqual(service.on_goal_match(match, ledger_instance=local_ledger, now=now), executed)
        self.assertEqual(len(local_ledger.actions), 2)
        self.assertEqual(local_ledger.get_grant(grant["grant_id"])["uses"], 1)

    def test_on_goal_match_removed_or_defaulted_emits_alert_card_without_invented_deadline(self):
        local_ledger = ledger.InMemoryLedger()
        now = "2026-12-10T15:00:00Z"

        evt = service.on_goal_match(
            {
                "change": {
                    "change_id": "chg_def",
                    "dataset_id": "jz4z-kudi",
                    "change": "changed",
                    "observed_at": now,
                    "fields": {
                        "ticket_number": "012345678X",
                        "hearing_status": "DEFAULTED",
                        "respondent_last_name": "SECRET_NAME",
                    },
                },
                "subscription": {
                    "sub_id": "sub_def",
                    "owner": "u3",
                    "key_type": "bbl",
                    "key_value": "1000010001",
                    "sensitive": True,
                    "consent_at": "2026-12-01T00:00:00Z",
                },
            },
            ledger_instance=local_ledger,
            now=now,
        )
        self.assertEqual(local_ledger.actions, {})
        self.assertEqual(evt["topic"], "card.ready")
        card = evt["payload"]
        self.assertEqual(card["kind"], "alert")
        self.assertEqual(card["action_ids"], [])
        self.assertIn("mailing or hand delivery", card["why_mine"])
        self.assertIn("******678X", card["title"])
        self.assertNotIn("012345678X", str(card))
        self.assertNotIn("SECRET_NAME", str(card))

    def test_on_report_verified_uses_ny_timezone_and_hearing_plan(self):
        local_ledger = ledger.InMemoryLedger()
        # At 04:30 UTC in summer, NYC is already on July 20 even without tzdata.
        with patch.object(playbooks, "NEW_YORK", None):
            act = service.on_report_verified(
                {
                    "kind": "summons",
                    "user_id": "u_ny",
                    "report_id": "rep_ny",
                    "summons_number": "012345678X",
                    "hearing_date": "2027-07-19",
                },
                ledger_instance=local_ledger,
                now="2027-07-20T04:30:00Z",
            )
        self.assertIsNotNone(act)
        self.assertEqual(act["payload"]["hearing_on"], "2027-07-19")
        self.assertEqual(act["payload"]["prep_by"], "2027-07-12")
        self.assertNotIn("event_start", act["payload"])


class ScheduledDispatchAndRouterTests(unittest.TestCase):
    def test_aware_clock_rejects_naive_values(self):
        for value in (datetime(2026, 12, 10, 12), "2026-12-10T12:00:00"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                service._resolve_now_utc(value)
        self.assertEqual(
            service._resolve_now_utc("2026-12-10T12:00:00-05:00"),
            datetime(2026, 12, 10, 17, tzinfo=timezone.utc),
        )

    def test_event_ledger_rejects_shared_deadline_database(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            shared = Path(tmpdir) / "deadlines.sqlite3"
            with patch.dict(os.environ, {"NYC_DEADLINES_DB": str(shared)}):
                with self.assertRaisesRegex(ValueError, "separate database"):
                    service.configure_watch_provider(
                        None, event_ledger=types.SimpleNamespace(db_path=str(shared))
                    )

    def test_direct_deadlines_query_uses_generator_watch_provider(self):
        watch = {"owner": "u_direct", "key_type": "bbl", "key_value": "3012340001"}
        with patch.object(service, "_WATCH_PROVIDER", lambda: (item for item in [watch])), patch.object(
            service, "_playbooks_deadlines_for", return_value={"answer": []}
        ) as query:
            result = service.deadlines_for("u_direct", now="2026-12-10T12:00:00Z")
        query.assert_called_once_with(
            "u_direct", keys=None, horizon_days=90,
            now="2026-12-10T12:00:00Z", watches=(watch,),
        )
        self.assertEqual(result, {"answer": []})

    def test_dispatch_materializes_generators_and_refreshes_for_revocation(self):
        watch = {"owner": "u_dispatch", "key_type": "bbl", "key_value": "3012340001"}
        provider_results = iter([(item for item in [watch]), iter(())])
        provider = lambda: next(provider_results)
        event = {"event_id": "event-1", "topic": "deadline.due", "payload": {}}
        ledger_stub = types.SimpleNamespace(db_path="dispatch.sqlite3")
        with patch.object(service, "_WATCH_PROVIDER", provider), patch.object(
            service, "_DEADLINE_EVENT_LEDGER", ledger_stub
        ), patch.object(service, "reserve_deadline_events", return_value=[event]) as reserve, patch.object(
            service, "reserve_missed_hearing_notifications", return_value=[]
        ), patch.object(service, "dispatch_deadline_event", return_value=False) as dispatch:
            result = service.dispatch_due_deadline_events(now="2026-12-10T12:00:00Z")
        reserve.assert_called_once_with((watch,), now="2026-12-10T12:00:00Z", horizon_days=1, limit=100)
        dispatch.assert_called_once_with(
            event, (), now="2026-12-10T12:00:00Z", accept=unittest.mock.ANY,
        )
        self.assertEqual(result["failed"], 1)

        single_snapshot = iter([watch])
        with patch.object(service, "_WATCH_PROVIDER", lambda: single_snapshot), patch.object(
            service, "_DEADLINE_EVENT_LEDGER", ledger_stub
        ), patch.object(service, "reserve_deadline_events", return_value=[event]), patch.object(
            service, "reserve_missed_hearing_notifications", return_value=[]
        ), patch.object(service, "dispatch_deadline_event", return_value=True) as dispatch:
            result = service.dispatch_due_deadline_events(now="2026-12-10T12:00:00Z")
        self.assertEqual(dispatch.call_args.args[1], (watch,))
        self.assertEqual(result["dispatched"], 1)

    def test_dispatch_due_deadline_events_noops_offline_and_dispatches_to_ledger(self):
        service.configure_watch_provider(None)
        noop = service.dispatch_due_deadline_events()
        self.assertTrue(noop["skipped"])
        self.assertEqual(noop["dispatched"], 0)

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "deadlines.sqlite3"
            old_env = os.environ.get("NYC_DEADLINES_DB")
            os.environ["NYC_DEADLINES_DB"] = str(db_path)
            try:
                collector_secret = b"test-collector-secret-for-dispatch"
                runner_secret = b"test-runner-secret-for-dispatch-32"
                watches = [
                    {
                        "owner": "u_disp",
                        "key_type": "bbl",
                        "key_value": "3012340001",
                        "consent_at": "2026-12-01T00:00:00Z",
                    }
                ]
                alias = collect_oath.operational_ticket_alias("000000041B", key_secret=collector_secret)
                snapshot = {
                    "origin": "official_nyc_open_data",
                    "dataset_id": "jz4z-kudi",
                    "data_class": collect_oath.PRIVATE_OPERATIONAL,
                    "identifier_scheme": collect_oath.OPERATIONAL_TICKET_SCHEME,
                    "as_of": "2026-12-10T12:00:00Z",
                    "fetch_started_at": "2026-12-10T12:05:00Z",
                    "complete_bbls": ["3012340001"],
                    "incomplete_bbls": {},
                    "oath_rows": [
                        {
                            "ticket_number": alias,
                            "hearing_date": "2026-12-18T00:00:00.000",
                            "hearing_status": "NEW ISSUANCE",
                            "hearing_result": "",
                            "violation_location_borough": "BROOKLYN",
                            "violation_location_block_no": "01234",
                            "violation_location_lot_no": "1",
                        }
                    ],
                }
                unconfirmed_default = {
                    **snapshot["oath_rows"][0],
                    "ticket_number": collect_oath.operational_ticket_alias("000000042B", key_secret=collector_secret),
                    "hearing_date": "2026-12-09T00:00:00.000",
                    "hearing_status": "DEFAULTED",
                    "hearing_result": "DEFAULTED",
                }
                confirmed_default = {
                    **unconfirmed_default,
                    "ticket_number": collect_oath.operational_ticket_alias("000000043B", key_secret=collector_secret),
                }
                snapshot["oath_rows"].extend([unconfirmed_default, confirmed_default])
                confirmed_key = playbooks._summons_hash(runner_secret, confirmed_default["ticket_number"])
                playbooks.run_overnight_checks(
                    snapshot,
                    watches,
                    now="2026-12-10T12:10:00Z",
                    key_secret=runner_secret,
                    default_notices={
                        ("u_disp", confirmed_key): {
                            "source": "user:u_disp",
                            "missed_hearing_on": "2026-12-09",
                            "default_notice_delivered_on": "2026-12-10",
                            "recorded_at": "2026-12-10T12:00:00Z",
                            "reopening_history": "first_request_confirmed",
                        },
                    },
                    holiday_calendar={"valid_from": "2026-01-01", "valid_through": "2027-12-31", "holidays": []},
                )

                event_db = Path(tmpdir) / "events.sqlite3"
                listener_deadlines = []
                dispatch_job = next(job["run"] for job in service.jobs if job["name"] == "deadlines.dispatch_due_events")
                finish = playbooks._finish_deadline_event
                failed_once = False

                def fail_first_ack(connection, event_id, token, *, delivered, clock):
                    nonlocal failed_once
                    if delivered and not failed_once:
                        failed_once = True
                        raise OSError("Simulated failure after outbox commit")
                    return finish(connection, event_id, token, delivered=delivered, clock=clock)

                local_ledger = ledger.SQLiteLedger(event_db)
                try:
                    service.configure_watch_provider(lambda: iter(watches), event_ledger=local_ledger)
                    with patch.object(playbooks, "_finish_deadline_event", fail_first_ack), self.assertLogs(service.__name__):
                        first = dispatch_job(now="2026-12-11T12:00:00Z")
                    self.assertEqual(first, {"reserved": 3, "dispatched": 2, "failed": 1, "skipped": False})
                finally:
                    local_ledger.close()

                reopened = ledger.SQLiteLedger(event_db)
                try:
                    def inspect_deadline(payload):
                        rows = playbooks.deadlines_for(
                            payload["user_id"], now="2026-12-11T12:01:00Z", watches=watches
                        )
                        listener_deadlines.extend(rows["answer"])

                    reopened.subscribe("deadline.due", inspect_deadline)
                    service.configure_watch_provider(lambda: iter(watches), event_ledger=reopened)
                    self.assertEqual(dispatch_job(now="2026-12-11T12:01:00Z")["dispatched"], 1)
                    due, = reopened.list_events("deadline.due")
                    self.assertEqual(due["payload"]["due_on"], "2026-12-11")
                    self.assertNotIn("payload", due["payload"])
                    self.assertEqual(listener_deadlines[0]["deadline_id"], due["payload"]["deadline_id"])
                    alerts = {event["payload"]["facts"][0]["kind"]: event
                              for event in reopened.list_events("card.ready")}
                    self.assertEqual(set(alerts), {"oath_default", "oath_default_notice"})
                    missing = alerts["oath_default"]
                    self.assertEqual(missing["payload"]["user_id"], "u_disp")
                    self.assertNotIn("2027-", json.dumps(missing))
                    self.assertEqual(missing["payload"]["dedupe_key"], missing["event_id"])
                    self.assertIn("2027-02-23", alerts["oath_default_notice"]["payload"]["why_mine"])
                finally:
                    reopened.close()
            finally:
                service.configure_watch_provider(None)
                if old_env is None:
                    os.environ.pop("NYC_DEADLINES_DB", None)
                else:
                    os.environ["NYC_DEADLINES_DB"] = old_env

    def test_router_exposes_authenticated_deadlines_playbooks_and_packets(self):
        routes: dict[tuple[str, str], object] = {}

        class FakeHTTPException(Exception):
            def __init__(self, status_code: int, detail: str = ""):
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        def fake_depends(dep):
            return dep

        class FakeRequest:
            def __init__(self, user_id=None):
                self.state = types.SimpleNamespace(user_id=user_id)

        class FakeAPIRouter:
            def get(self, path: str):
                def deco(fn):
                    routes[("GET", path)] = fn
                    return fn
                return deco

            def post(self, path: str):
                def deco(fn):
                    routes[("POST", path)] = fn
                    return fn
                return deco

        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.APIRouter = FakeAPIRouter  # type: ignore[attr-defined]
        fake_fastapi.Depends = fake_depends  # type: ignore[attr-defined]
        fake_fastapi.HTTPException = FakeHTTPException  # type: ignore[attr-defined]
        fake_fastapi.Request = FakeRequest  # type: ignore[attr-defined]

        local_ledger = ledger.InMemoryLedger()
        with patch.dict(sys.modules, {"fastapi": fake_fastapi}):
            service.build_router(ledger_instance=local_ledger)

        watches = [{"owner": "u_r", "key_type": "bbl", "key_value": "3012340001"}]
        with patch.object(service, "_WATCH_PROVIDER", lambda: iter(watches)), patch.object(
            service, "deadlines_for", return_value={"answer": []},
        ) as list_deadlines:
            reply = routes[("GET", "/deadlines")](horizon_days=90, session_user_id="u_r")
            list_deadlines.assert_called_once_with("u_r", horizon_days=90)
            self.assertEqual(reply["answer"], [])

        # POST /playbooks/{playbook_id}/run rejects spoofed user_id and previews cleanly
        with self.assertRaises(FakeHTTPException) as spoof_pb:
            routes[("POST", "/playbooks/{playbook_id}/run")](
                "oath-never-default",
                {"user_id": "victim", "trigger": {"hearing_date": "2027-01-19"}},
                session_user_id="u_r",
            )
        self.assertEqual(spoof_pb.exception.status_code, 403)

        pb_reply = routes[("POST", "/playbooks/{playbook_id}/run")](
            "oath-never-default",
            {
                "trigger": {
                    "source": "jz4z-kudi",
                    "as_of": "2026-12-10T10:00:00Z",
                    "key_hash": "a" * 64,
                    "hearing_date": "2027-01-19",
                    "hearing_status": "NEW ISSUANCE",
                },
                "now": "2026-12-10T12:00:00Z",
            },
            session_user_id="u_r",
        )
        self.assertIn("answer", pb_reply)
        self.assertIsInstance(pb_reply["answer"], dict)
        self.assertEqual(pb_reply["answer"]["status"], "dry_run")
        self.assertEqual(len(pb_reply["answer"]["deadlines"]), 1)

        # POST /packets/render rejects spoofed user_id, rejects non-list facts, proposes Tier-L action on target_ledger
        with self.assertRaises(FakeHTTPException) as spoof_pkt:
            routes[("POST", "/packets/render")](
                {"user_id": "victim", "kind": "hearing_checklist", "facts": []},
                session_user_id="u_r",
            )
        self.assertEqual(spoof_pkt.exception.status_code, 403)

        with self.assertRaises(FakeHTTPException) as bad_facts:
            routes[("POST", "/packets/render")](
                {"kind": "hearing_checklist", "facts": "not-a-list"},
                session_user_id="u_r",
            )
        self.assertEqual(bad_facts.exception.status_code, 400)

        for endpoint, body in (
            ("/grants", {"scope": 123}),
            ("/grants", {"limits": "bad"}),
            ("/grants", {"expires_at": "not-an-iso-date"}),
            ("/grants", {"limits": {"max_per_day": "many"}}),
            ("/approvals/{action_id}/decide", {"edits": "bad"}),
            ("/playbooks/{playbook_id}/run", {"goal_id": 123}),
        ):
            with self.subTest(endpoint=endpoint, body=body):
                with self.assertRaises(FakeHTTPException) as invalid_body:
                    if endpoint == "/approvals/{action_id}/decide":
                        routes[("POST", endpoint)]("missing", body, session_user_id="u_r")
                    elif endpoint == "/playbooks/{playbook_id}/run":
                        routes[("POST", endpoint)]("oath-never-default", body, session_user_id="u_r")
                    else:
                        routes[("POST", endpoint)](body, session_user_id="u_r")
                self.assertEqual(invalid_body.exception.status_code, 400)

        pkt_action = routes[("POST", "/packets/render")](
            {
                "kind": "hearing_checklist",
                "facts": [{"kind": "oath_hearing", "source": "jz4z-kudi"}],
            },
            session_user_id="u_r",
        )
        self.assertEqual(pkt_action["tier"], "L")
        self.assertEqual(pkt_action["status"], "proposed")
        self.assertEqual(pkt_action["user_id"], "u_r")
        self.assertIn(pkt_action["action_id"], local_ledger.actions)

    def test_real_fastapi_binds_the_session_and_forwards_host_packet_resolver(self):
        try:
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("FastAPI test client is optional")

        def resolve_heat(user_id, facts):
            self.assertEqual(user_id, "u_router")
            self.assertEqual(facts, [{"fact_id": "heat-1"}])
            return [{
                "source": f"user:{user_id}",
                "fetched_at": "2026-12-10T12:00:00Z",
                "value": {"indoor_f": 56},
            }]

        app = FastAPI()

        @app.middleware("http")
        async def bind_test_session(request, call_next):
            if request.headers.get("x-test-session") == "present":
                request.state.user_id = "u_router"
            return await call_next(request)

        local_ledger = ledger.InMemoryLedger()
        self.addCleanup(local_ledger.close)
        app.include_router(service.build_router(local_ledger, resolve_heat_evidence=resolve_heat))
        with TestClient(app) as client:
            self.assertEqual(client.get("/deadlines").status_code, 401)
            headers = {"x-test-session": "present"}
            self.assertEqual(client.get("/deadlines?user_id=other", headers=headers).status_code, 403)
            response = client.post(
                "/packets/render", json={"kind": "heat_log", "facts": [{"fact_id": "heat-1"}]}, headers=headers,
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["payload"]["facts"][0]["value"]["indoor_f"], 56)


if __name__ == "__main__":
    unittest.main()
