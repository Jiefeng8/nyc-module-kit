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
    def test_on_goal_match_ignores_non_oath_and_missing_or_expired_consent(self):
        local_ledger = ledger.InMemoryLedger()
        now = "2026-12-10T15:00:00Z"

        # Non-OATH dataset ignored
        self.assertIsNone(
            service.on_goal_match(
                {
                    "change": {"dataset_id": "erm2-nwe9", "change": "new", "fields": {"hearing_date": "2027-01-19"}},
                    "subscription": {"owner": "u1", "key_type": "bbl", "consent_at": "2026-12-01T00:00:00Z"},
                },
                ledger_instance=local_ledger,
                now=now,
            )
        )

        # Missing consent_at on sensitive key fails closed
        self.assertIsNone(
            service.on_goal_match(
                {
                    "change": {"dataset_id": "jz4z-kudi", "change": "new", "fields": {"hearing_date": "2027-01-19"}},
                    "subscription": {"owner": "u1", "key_type": "summons", "sensitive": True},
                },
                ledger_instance=local_ledger,
                now=now,
            )
        )

        # Expired consent fails closed
        self.assertIsNone(
            service.on_goal_match(
                {
                    "change": {"dataset_id": "jz4z-kudi", "change": "new", "fields": {"hearing_date": "2027-01-19"}},
                    "subscription": {
                        "owner": "u1",
                        "key_type": "summons",
                        "sensitive": True,
                        "consent_at": "2026-11-01T00:00:00Z",
                        "expires_at": "2026-12-09T00:00:00Z",
                    },
                },
                ledger_instance=local_ledger,
                now=now,
            )
        )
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
                    "fields": {
                        "ticket_number": "012345678X",
                        "hearing_date": "2027-01-19",
                        "hearing_status": "SCHEDULED",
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
        )
        executed = service.on_goal_match(
            {
                "change": {
                    "change_id": "chg_2",
                    "source_id": "oath-hearings",
                    "change": "changed",
                    "fields": {"ticket_number": "9988776655", "hearing_date": "2027-02-10"},
                },
                "subscription": {
                    "sub_id": "sub_2",
                    "owner": "u2",
                    "key_type": "bbl",
                    "key_value": "1000010001",
                    "sensitive": True,
                    "consent_at": "2026-12-01T00:00:00Z",
                },
            },
            ledger_instance=local_ledger,
            now=now,
        )
        self.assertEqual(executed["status"], "executed")
        self.assertEqual(executed["decided_by"], f"grant:{grant['grant_id']}")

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
        # 2027-01-20T02:00:00Z is still 2027-01-19 in America/New_York (same day as hearing)
        act = service.on_report_verified(
            {
                "kind": "summons",
                "user_id": "u_ny",
                "report_id": "rep_ny",
                "summons_number": "012345678X",
                "hearing_date": "2027-01-19",
            },
            ledger_instance=local_ledger,
            now="2027-01-20T02:00:00Z",
        )
        self.assertIsNotNone(act)
        self.assertEqual(act["payload"]["hearing_on"], "2027-01-19")
        self.assertEqual(act["payload"]["prep_by"], "2027-01-12")
        self.assertEqual(act["payload"]["event_start"], "2027-01-19T09:00:00Z")


class ScheduledDispatchAndRouterTests(unittest.TestCase):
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
                playbooks.run_overnight_checks(
                    snapshot,
                    watches,
                    now="2026-12-10T12:10:00Z",
                    key_secret=runner_secret,
                )

                local_ledger = ledger.InMemoryLedger()
                summary = service.dispatch_due_deadline_events(
                    watches=watches,
                    now="2026-12-11T12:00:00Z",
                    ledger_instance=local_ledger,
                    horizon_days=1,
                )
                self.assertFalse(summary["skipped"])
                self.assertEqual(summary["failed"], 0)
                self.assertGreaterEqual(summary["dispatched"], 1)

                due_events = local_ledger.list_events("deadline.due")
                self.assertEqual(len(due_events), summary["dispatched"])
            finally:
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

        # GET /deadlines returns Reply shape
        reply = routes[("GET", "/deadlines")](horizon_days=90, session_user_id="u_r")
        self.assertIn("answer", reply)
        self.assertIsInstance(reply["answer"], list)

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


if __name__ == "__main__":
    unittest.main()
