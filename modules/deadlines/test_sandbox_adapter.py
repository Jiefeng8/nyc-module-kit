"""Exercise the real worker with an in-memory mock of the E2B SDK boundary."""

from contextlib import closing
import json
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import ledger
import packets
import sandbox_adapter as adapter
import sandbox_worker
import verify_summons


class SandboxAdapterTests(unittest.TestCase):
    def setUp(self):
        self.uploads = {}
        self.sandbox = Mock(sandbox_id="sandbox-test")
        self.sandbox.files.write.side_effect = lambda name, data, **_: self.uploads.__setitem__(name, data)
        self.sandbox.commands.run.side_effect = self.run_worker
        self.sandbox.files.get_info.side_effect = lambda name, **_: SimpleNamespace(size=len(self.uploads[name]))
        self.sandbox.files.read.side_effect = lambda name, **_: iter([self.uploads[name]])
        self.create = Mock(return_value=self.sandbox)
        self.log = Mock()
        self.adapter = adapter.E2BDeadlines(eval_template="eval-pinned", pdf_template="pdf-pinned",
                                            create=self.create, log=self.log)

    def run_worker(self, *_args, cwd, **_options):
        job = json.loads(self.uploads[f"{cwd}/input.json"])
        fixture = self.uploads.get(f"{cwd}/fixture.json")
        result = sandbox_worker.run_job(job, json.loads(fixture) if fixture is not None else None)
        self.uploads[f"{cwd}/output"] = result if isinstance(result, bytes) else json.dumps(result).encode()
        return SimpleNamespace(exit_code=0)

    def test_fixture_and_replay_use_separate_private_sandboxes(self):
        self.assertEqual(self.adapter.verify_fixture("sample_verified_1")["result"], "verified")
        score = self.adapter.evaluate_synthetic()
        self.assertGreaterEqual(score["n_cases"], 50)
        self.assertTrue(score["verified_precision_gate_passed"])
        self.assertEqual(self.create.call_count, 2)
        for call in self.create.call_args_list:
            self.assertEqual(call.kwargs["template"], "eval-pinned")
            self.assertEqual(call.kwargs["envs"], {})
            self.assertIs(call.kwargs["allow_internet_access"], False)
            self.assertEqual(call.kwargs["network"], {"allow_public_traffic": False})
        self.assertEqual(self.sandbox.kill.call_count, 2)
        self.assertEqual({call.args[0] for call in self.sandbox.commands.run.call_args_list}, {adapter.WORKER_COMMAND})
        self.assertEqual(self.log.call_args.args[0]["exit"], "ok")
        self.assertNotIn("ledger.py", self.log.call_args.args[0]["input_hashes"])

    def test_configured_factory_requires_explicit_sdk_network_controls(self):
        create = Mock()

        def old_sdk_create(*, allow_internet_access=None, **options):
            return create(allow_internet_access=allow_internet_access, **options)

        def reviewed_sdk_create(*, allow_internet_access=None, network=None, **options):
            return create(allow_internet_access=allow_internet_access, network=network, **options)

        network = {"allow_public_traffic": False}
        sdk = SimpleNamespace(Sandbox=SimpleNamespace(create=old_sdk_create))
        with patch.dict(sys.modules, {"e2b": sdk}), patch.dict(os.environ, {"E2B_API_KEY": "fake-test-key"}):
            with self.assertRaisesRegex(adapter.SandboxError, "explicit network controls"):
                adapter._configured_factory(allow_internet_access=False, network=network)
            create.assert_not_called()
            sdk.Sandbox.create = reviewed_sdk_create
            adapter._configured_factory(allow_internet_access=False, network=network)
        create.assert_called_once_with(allow_internet_access=False, network=network)

    def test_explicit_version_tag_selects_the_reviewed_role_template(self):
        tagged = adapter.E2BDeadlines(eval_template="nyc-eval:deadlines-v1", pdf_template="nyc-pdf:deadlines-v1",
                                      create=self.create, log=self.log)
        tagged.verify_fixture("sample_verified_1")
        self.assertEqual(self.create.call_args.kwargs["template"], "nyc-eval:deadlines-v1")
        for malformed in ("nyc-eval:", "nyc-eval:version:other", "https://example.invalid/nyc-eval", "nyc-eval:bad\ntag"):
            with self.subTest(template=malformed), self.assertRaises(adapter.SandboxError):
                adapter.E2BDeadlines(eval_template=malformed, pdf_template="pdf-pinned")

    def test_protected_check_projects_data_and_preserves_lot_mismatch(self):
        alias = "a" * 64
        report = {"report_id": "real-host-reference", "subject_key": {"type": "bbl", "value": "3012340001"},
                  "claim": {"summons_number": alias, "hearing_date": "2026-12-15", "note": "UNTRUSTED_PRIVATE_TEXT"}}
        row = {"ticket_number": alias, "hearing_date": "2026-12-15", "violation_location_borough": "BROOKLYN",
               "violation_location_block_no": "1234", "violation_location_lot_no": "1", "name": "UNTRUSTED_NAME"}
        inputs = {"as_of": "2026-12-07T00:00:00Z", "now": "2026-12-07T00:00:00Z", "oath_rows": [row],
                  "identifier_scheme": verify_summons.OPERATIONAL_TICKET_SCHEME}
        result = self.adapter.verify(report, inputs)
        self.assertEqual(result["result"], "verified")
        self.assertEqual(result["sandbox_run_id"], self.log.call_args.args[0]["job_id"])
        sent = self.uploads[adapter.WORKSPACE + "/input.json"]
        for private in (alias, "UNTRUSTED_NAME", "UNTRUSTED_PRIVATE_TEXT", "3012340001", "real-host-reference"):
            self.assertNotIn(private.encode(), sent)
        report["subject_key"]["value"] = "3012340002"
        self.assertEqual(self.adapter.verify(report, inputs)["result"], "unverifiable")
        report["claim"]["summons_number"] = "000000012X"
        with self.assertRaisesRegex(adapter.SandboxError, "protected summons aliases"):
            self.adapter.verify(report, inputs)
        self.assertEqual(self.create.call_count, 2)

        def wrong_report(*args, cwd, **options):
            response = self.run_worker(*args, cwd=cwd, **options)
            path = f"{cwd}/output"
            value = json.loads(self.uploads[path])
            value.update(report_id="different_report", verification_id="ver_different_report")
            self.uploads[path] = json.dumps(value).encode()
            return response

        report["claim"]["summons_number"] = alias
        self.sandbox.commands.run.side_effect = wrong_report
        with self.assertRaisesRegex(adapter.SandboxError, "did not match the request"):
            self.adapter.verify(report, inputs)
        self.assertEqual(self.log.call_args.args[0]["exit"], "failed")

    def test_failed_worker_timeout_and_oversized_output_clean_up(self):
        sdk_timeout = type("TimeoutException", (Exception,), {"__module__": "e2b.exceptions"})
        for error, message in ((TimeoutError("secret"), "timed out"), (sdk_timeout("private"), "timed out"),
                               (OSError("private"), "unavailable")):
            with self.subTest(error=type(error).__name__):
                self.sandbox.commands.run.side_effect = error
                with self.assertRaisesRegex(adapter.SandboxError, message):
                    self.adapter.evaluate_synthetic()
        self.sandbox.commands.run.side_effect = self.run_worker
        self.sandbox.files.get_info.side_effect = None
        self.sandbox.files.get_info.return_value = SimpleNamespace(size=sandbox_worker.MAX_OUTPUT_BYTES + 1)
        with self.assertRaisesRegex(adapter.SandboxError, "output size"):
            self.adapter.evaluate_synthetic()
        self.sandbox.files.read.assert_not_called()
        self.assertEqual(self.sandbox.kill.call_count, 4)

    def test_invalid_output_and_cleanup_failure_do_not_return_a_finding(self):
        self.sandbox.files.read.side_effect = None
        self.sandbox.files.read.return_value = iter([b"{}"])
        self.sandbox.files.get_info.side_effect = None
        self.sandbox.files.get_info.return_value = SimpleNamespace(size=2)
        with self.assertRaisesRegex(adapter.SandboxError, "Invalid sandbox verification"):
            self.adapter.verify_fixture("sample_verified_1")
        self.sandbox.files.read.side_effect = lambda name, **_: iter([self.uploads[name]])
        self.sandbox.files.get_info.side_effect = lambda name, **_: SimpleNamespace(size=len(self.uploads[name]))
        self.sandbox.kill.side_effect = OSError("private cleanup reason")
        with self.assertRaisesRegex(adapter.SandboxError, "cleanup could not be confirmed"):
            self.adapter.verify_fixture("sample_verified_1")
        self.assertEqual(self.log.call_args.args[0]["exit"], "cleanup_failed")

    def test_approved_pdf_uses_worker_for_both_kinds_and_checks_exact_bytes(self):
        now = "2026-12-07T00:00:00Z"
        hearing = [{"source": packets.OATH_SOURCE, "fetched_at": now, "value": {"hearing_on": "2026-12-15"}}]
        heat = [{"source": "NWS", "fetched_at": now, "value": {"outdoor_f": 35}}]
        with closing(ledger.SQLiteLedger()) as actions:
            for kind in packets.TITLES:
                candidate = hearing if kind == "hearing_checklist" else heat
                options = {"ledger": actions, "user_id": "owner", "resolve_hearing_evidence": lambda *_: (hearing, None),
                           "resolve_heat_evidence": lambda *_: heat}
                action = packets.render_packet(kind, candidate, **options)
                with self.assertRaises(PermissionError):
                    packets.approved_packet_pdf(action["action_id"], **options, now=now, render_in_sandbox=self.adapter.render_pdf)
                actions.decide(action["action_id"], "approve", plan_hash=action["plan_hash"], user_id="owner")
                local = packets.approved_packet_pdf(action["action_id"], **options, now=now)
                self.assertEqual(packets.approved_packet_pdf(action["action_id"], **options, now=now,
                                                             render_in_sandbox=self.adapter.render_pdf), local)
                with self.assertRaisesRegex(ValueError, "did not match"):
                    packets.approved_packet_pdf(action["action_id"], **options, now=now, render_in_sandbox=lambda *_: b"bad")
        self.assertEqual(self.create.call_count, 2)
