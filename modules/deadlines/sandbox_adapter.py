"""Host-side adapter for the reviewed Deadlines E2B templates."""

from datetime import datetime, timezone
from hashlib import sha256
from inspect import signature
import json
import logging
import os
from pathlib import Path
import re
from secrets import token_hex
from time import monotonic

if __package__:
    from . import packets, replay, sandbox_worker, verify_summons
else:
    import packets
    import replay
    import sandbox_worker
    import verify_summons


ROOT = Path(__file__).resolve().parent
WORKSPACE = "/tmp/deadlines-job"
WORKER_FILES = ("sandbox_worker.py", "pdf_render.py", "replay.py", "verify_summons.py")
WORKER_COMMAND = "python3 -E -B sandbox_worker.py >/dev/null 2>&1"
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
TEMPLATE_REFERENCE = re.compile(r"[A-Za-z0-9_-]{1,128}(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,63})?")


class SandboxError(RuntimeError):
    """A sanitized job failure. The caller must not treat it as a city finding."""


def _configured_factory(**options):
    if not os.environ.get("E2B_API_KEY"):
        raise SandboxError("E2B is unavailable: configure the host API key.")
    try:
        from e2b import Sandbox
    except ImportError:
        raise SandboxError("E2B is unavailable: install the host SDK.") from None
    parameters = signature(Sandbox.create).parameters
    if not {"allow_internet_access", "network"} <= parameters.keys():
        raise SandboxError("E2B is unavailable: the host SDK must support explicit network controls.")
    return Sandbox.create(**options)


def _log_lifecycle(record):
    logging.getLogger(__name__).info("%s", json.dumps(record, sort_keys=True))


class E2BDeadlines:
    """Run deterministic work. The authenticated host retains all write authority."""

    def __init__(self, *, eval_template, pdf_template, create=_configured_factory, log=_log_lifecycle):
        if not all(isinstance(value, str) and TEMPLATE_REFERENCE.fullmatch(value)
                   for value in (eval_template, pdf_template)):
            raise SandboxError("Configure the reviewed E2B template IDs or versioned names on the host.")
        self.eval_template = eval_template
        self.pdf_template = pdf_template
        self.create = create
        self.log = log

    def _run(self, job, validate, *, fixture=False, include_run_id=False):
        payload = json.dumps(job, allow_nan=False).encode("ascii")
        if len(payload) > sandbox_worker.MAX_INPUT_BYTES:
            raise SandboxError("Sandbox input exceeds the size limit.")
        files = {name: (ROOT / name).read_bytes() for name in WORKER_FILES}
        files["input.json"] = payload
        if fixture:
            data = (ROOT / "fixtures" / "oath_sample.json").read_bytes()
            if len(data) > sandbox_worker.MAX_INPUT_BYTES:
                raise SandboxError("The sandbox fixture must be a bounded synthetic bundle.")
            bundle = json.loads(data)
            if bundle.get("origin") != "synthetic":
                raise SandboxError("The sandbox fixture must be a bounded synthetic bundle.")
            if job["operation"] == "fixture" and not any(case["fixture_id"] == job["case_id"] for case in bundle["cases"]):
                raise SandboxError("Unknown synthetic fixture ID.")
            files["fixture.json"] = data

        template = self.pdf_template if job["operation"] == "pdf" else self.eval_template
        duration = 60 if job["operation"] == "pdf" else 90
        start = monotonic()
        record = {"job_id": token_hex(16), "module": "deadlines", "template": template,
                  "sandbox_id": None, "created_at": None, "killed_at": None, "internet": False,
                  "input_hashes": {name: sha256(data).hexdigest() for name, data in files.items()},
                  "output_hashes": {}, "exit": "failed", "est_cost": None}
        sandbox = None
        cleanup_failed = False

        def remaining():
            seconds = duration - 5 - (monotonic() - start)
            if seconds <= 0:
                raise TimeoutError
            return min(seconds, 15)

        try:
            sandbox = self.create(template=template, timeout=duration, request_timeout=remaining(),
                                  allow_internet_access=False, network={"allow_public_traffic": False}, envs={})
            sandbox_id = sandbox.sandbox_id
            record["sandbox_id"] = sandbox_id if isinstance(sandbox_id, str) and SAFE_ID.fullmatch(sandbox_id) else None
            record["created_at"] = datetime.now(timezone.utc).isoformat()
            sandbox.files.make_dir(WORKSPACE, request_timeout=remaining())
            for name, data in files.items():
                sandbox.files.write(f"{WORKSPACE}/{name}", data, request_timeout=remaining())
            result = sandbox.commands.run(WORKER_COMMAND, cwd=WORKSPACE,
                                          timeout=remaining(), request_timeout=remaining())
            if result.exit_code != 0:
                raise SandboxError("The sandbox worker failed.")
            output = f"{WORKSPACE}/output"
            size = sandbox.files.get_info(output, request_timeout=remaining()).size
            if type(size) is not int or not 1 <= size <= sandbox_worker.MAX_OUTPUT_BYTES:
                raise SandboxError("The sandbox produced an invalid output size.")
            stream = sandbox.files.read(output, format="stream", request_timeout=remaining())
            raw = bytearray()
            try:
                for chunk in stream:
                    remaining()
                    if not isinstance(chunk, bytes) or len(raw) + len(chunk) > size:
                        raise SandboxError("The sandbox output exceeded its declared size.")
                    raw.extend(chunk)
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()
            if len(raw) != size:
                raise SandboxError("The sandbox output size did not match.")
            record["output_hashes"]["output"] = sha256(raw).hexdigest()
            value = validate(bytes(raw))
            record["exit"] = "ok"
        except SandboxError:
            raise
        except Exception as error:
            if isinstance(error, TimeoutError) or any(
                cls.__module__ == "e2b.exceptions" and cls.__name__ == "TimeoutException"
                for cls in type(error).__mro__
            ):
                record["exit"] = "timeout"
                raise SandboxError("The sandbox job timed out.") from None
            # SDK exceptions can contain environment details or command output.
            raise SandboxError("The sandbox is unavailable or returned invalid data.") from None
        finally:
            if sandbox is not None:
                try:
                    sandbox.kill(request_timeout=5)
                    record["killed_at"] = datetime.now(timezone.utc).isoformat()
                except Exception:
                    cleanup_failed = True
                    record["exit"] = "cleanup_failed"
            record["seconds"] = round(monotonic() - start, 3)
            self.log(record)
        if cleanup_failed:
            raise SandboxError("The sandbox cleanup could not be confirmed.")
        return {**value, "sandbox_run_id": record["job_id"]} if include_run_id else value

    def verify_fixture(self, case_id):
        if not isinstance(case_id, str) or not SAFE_ID.fullmatch(case_id):
            raise SandboxError("Invalid synthetic fixture ID.")
        return self._run({"operation": "fixture", "case_id": case_id}, _verification, fixture=True)

    def verify(self, report, inputs):
        """Check host-authorized protected inputs without sending stable IDs or BBLs."""
        job = _verification_job(report, inputs)
        source_refs = {"alias:" + row["ticket_number"][:12] for row in job["inputs"]["oath_rows"]}

        def validate(raw):
            result = _verification(raw)
            if (result["report_id"] != "sandbox_report"
                or verify_summons._parse_instant(result["ran_at"]) != verify_summons._parse_instant(job["inputs"]["now"])
                or any(source["row_ref"] not in source_refs or source["as_of"] != job["inputs"]["as_of"]
                       for source in result["sources"])):
                raise SandboxError("The verification response did not match the request.")
            return result

        result = self._run(job, validate, include_run_id=True)
        report_id = report.get("report_id")
        report_id = report_id if isinstance(report_id, str) and SAFE_ID.fullmatch(report_id) else "unknown"
        return {**result, "report_id": report_id, "verification_id": f"ver_{report_id}"}

    def evaluate_synthetic(self):
        return self._run({"operation": "replay"}, _score, fixture=True)

    def render_pdf(self, kind, facts, *, lang="en"):
        """Render an already authorized and projected packet. Does not approve it."""
        if kind not in packets.SUPPORTED_KINDS or packets._project_facts(kind, facts, "", stored=True) != facts:
            raise SandboxError("PDF rendering requires projected packet evidence.")
        if lang not in packets.pdf_locale.LANGUAGES:
            raise SandboxError("Unsupported PDF packet language.")
        if lang != "en":
            return self._run({"operation": "pdf", **packets._localized_recipe(kind, facts, lang)}, _pdf)
        lines = packets._packet_lines(kind, facts)
        job = {"operation": "pdf", "title": packets.TITLES[kind], "lines": lines, "notice": packets.UNOFFICIAL_NOTICE}
        return self._run(job, _pdf)


def _verification_job(report, inputs):
    if not isinstance(report, dict) or not isinstance(inputs, dict):
        raise SandboxError("Invalid protected verification inputs.")
    now = verify_summons._parse_instant(inputs.get("now"))
    as_of = verify_summons._parse_instant(inputs.get("as_of"))
    rows = inputs.get("oath_rows")
    scheme = inputs.get("identifier_scheme")
    if (now is None or as_of is None or not isinstance(rows, (list, tuple))
        or len(rows) > verify_summons.MAX_OATH_SNAPSHOT_ROWS or scheme not in verify_summons.PROTECTED_SCHEMES):
        raise SandboxError("A bounded protected snapshot with explicit scheme and clocks is required.")

    def protected(value):
        if not isinstance(value, str) or not verify_summons.PROTECTED_TICKET_PATTERN.fullmatch(value):
            raise SandboxError("Only existing protected summons aliases may enter sandbox verification.")
        return value

    aliases, lots = {}, {}

    def alias(value):
        key = protected(value)
        if key not in aliases:
            aliases[key] = token_hex(32)
        return aliases[key]

    def day(value):
        parsed = verify_summons.parse_sane_date(value, today=now.date())
        return parsed.isoformat() if parsed else None

    def lot(value):
        if value not in lots:
            # Preserve BBL equality without disclosing the real location.
            lots[value] = f"3{len(lots) + 1:05d}0001"
        return lots[value]

    claim = report.get("claim")
    if not isinstance(claim, dict):
        raise SandboxError("A protected summons claim is required.")
    sanitized = {"report_id": "sandbox_report", "claim": {}}
    if "identifier_scheme" in report:
        declared = report["identifier_scheme"]
        sanitized["identifier_scheme"] = declared if declared in verify_summons.PROTECTED_SCHEMES else "unsupported"
    for name in ("hearing_date", "value"):
        if name in claim:
            sanitized["claim"][name] = day(claim[name])
    if "field" in claim:
        sanitized["claim"]["field"] = "hearing_date" if claim["field"] == "hearing_date" else "unsupported"
    if claim.get("summons_number") is not None:
        sanitized["claim"]["summons_number"] = alias(claim["summons_number"])
    subject = report.get("subject_key")
    if subject is not None:
        if not isinstance(subject, dict) or subject.get("type") not in ("bbl", "summons_number"):
            raise SandboxError("Unsupported verification subject.")
        key_type, value = subject["type"], subject.get("value")
        if key_type == "bbl":
            valid_bbl = isinstance(value, str) and re.fullmatch(r"[1-5][0-9]{9}", value)
            value = lot(value) if valid_bbl and int(value[1:6]) and int(value[6:]) else ""
        else:
            value = alias(value)
        sanitized["subject_key"] = {"type": key_type, "value": value}
    if not aliases:
        raise SandboxError("A protected summons claim is required.")

    matched = []
    for row in rows:
        key = protected(row.get("ticket_number") if isinstance(row, dict) else None)
        if key not in aliases:
            continue
        if len(matched) == 256:
            raise SandboxError("Too many matching OATH observations for sandbox verification.")
        clean = {"ticket_number": aliases[key], "hearing_date": day(row.get("hearing_date"))}
        bbl = verify_summons.derive_bbl(row)
        if bbl is not None:
            replacement = lot(bbl)
            clean.update(violation_location_borough="BROOKLYN", violation_location_block_no=replacement[1:6],
                         violation_location_lot_no=replacement[6:])
        matched.append(clean)
    return {"operation": "verify", "report": sanitized, "inputs": {
        "now": now.isoformat(), "as_of": as_of.isoformat(), "identifier_scheme": scheme, "oath_rows": matched,
    }}


def _verification(raw):
    value = json.loads(raw)
    states = {"verified": "agrees", "contradicted": "disagrees", "unverifiable": "silent"}
    if (not isinstance(value, dict) or set(value) != {"verification_id", "report_id", "check_id", "sources", "result",
                                                     "official_status", "ran_at", "explanation"}
        or value["check_id"] != verify_summons.CHECK_ID or value["result"] not in states
        or value["official_status"] != states[value["result"]] or not isinstance(value["report_id"], str)
        or not SAFE_ID.fullmatch(value["report_id"]) or value["verification_id"] != f"ver_{value['report_id']}"
        or verify_summons._parse_instant(value["ran_at"]) is None or not isinstance(value["explanation"], str)
        or not 1 <= len(value["explanation"]) <= 500 or not value["explanation"].isascii()
        or not isinstance(value["sources"], list) or len(value["sources"]) > 1
        or value["result"] != "unverifiable" and not value["sources"]):
        raise SandboxError("Invalid sandbox verification result.")
    for source in value["sources"]:
        if (not isinstance(source, dict) or set(source) != {"name", "dataset_id", "as_of", "row_ref"}
            or source["name"] != "OATH Hearings Division Case Status" or source["dataset_id"] != "jz4z-kudi"
            or verify_summons._parse_instant(source["as_of"]) is None or not isinstance(source["row_ref"], str)
            or not re.fullmatch(r"(?:alias:[0-9a-f]{12}|\*{4}[0-9]{3}[0-9A-Za-z])", source["row_ref"])):
            raise SandboxError("Invalid sandbox verification source.")
    return value


def _score(raw):
    value = json.loads(raw)
    expected_fields = {"origin", "official_historical_replay_evaluated", "n_cases", "mismatches",
                       *replay._score_replay([])}
    if (not isinstance(value, dict) or set(value) != expected_fields or value["origin"] != "synthetic"
        or value["official_historical_replay_evaluated"] is not False):
        raise SandboxError("Invalid sandbox replay result.")
    states = set(replay.REPLAY_STATES)
    matrix = value["confusion_matrix_expected_by_actual"]
    if (not isinstance(matrix, dict) or set(matrix) != states
        or any(not isinstance(row, dict) or set(row) != states or any(type(n) is not int or not 0 <= n <= 500 for n in row.values())
               for row in matrix.values())):
        raise SandboxError("Invalid sandbox replay confusion matrix.")
    outcomes = [(expected, actual) for expected, row in matrix.items() for actual, count in row.items() for _ in range(count)]
    if (type(value["n_cases"]) is not int or not 50 <= len(outcomes) == value["n_cases"] <= 500
        or any(value[key] != metric for key, metric in replay._score_replay(outcomes).items())):
        raise SandboxError("Inconsistent sandbox replay scores.")
    mismatches = value["mismatches"]
    if (not isinstance(mismatches, list) or len(mismatches) != sum(expected != actual for expected, actual in outcomes)
        or any(not isinstance(item, dict) or set(item) != {"fixture_id", "expected", "actual"}
               or not isinstance(item["fixture_id"], str) or not SAFE_ID.fullmatch(item["fixture_id"])
               or item["expected"] not in states or item["actual"] not in states for item in mismatches)):
        raise SandboxError("Invalid sandbox replay mismatches.")
    return value


def _pdf(raw):
    if not raw.startswith(b"%PDF-1.4\n") or not raw.endswith(b"%%EOF\n"):
        raise SandboxError("Invalid sandbox PDF.")
    return raw


def main():
    """Run the configured cloud smoke test using only synthetic inputs."""
    import argparse

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--live-smoke", action="store_true", required=True, help="Run four fresh E2B jobs.")
    parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        adapter = E2BDeadlines(eval_template=os.environ.get("NYC_DEADLINES_E2B_EVAL_TEMPLATE"),
                               pdf_template=os.environ.get("NYC_DEADLINES_E2B_PDF_TEMPLATE"))
        verification = adapter.verify_fixture("sample_verified_1")
        scores = adapter.evaluate_synthetic()
        if verification["result"] != "verified" or not scores["verified_precision_gate_passed"]:
            raise SandboxError("The synthetic smoke checks failed.")
        when = "2026-12-07T12:00:00Z"
        samples = (("hearing_checklist", packets.OATH_SOURCE, {"hearing_on": "2026-12-19"}),
                   ("heat_log", "NWS", {"outdoor_f": 34}))
        for kind, source, value in samples:
            facts = packets._project_facts(kind, [{"source": source, "fetched_at": when, "value": value,
                                                  "replayed": True}], "demo")
            expected = packets._pdf_document(packets.TITLES[kind], packets._packet_lines(kind, facts))
            if adapter.render_pdf(kind, facts) != expected:
                raise SandboxError("The sandbox PDF did not match local rendering.")
    except SandboxError as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Live E2B smoke passed, including {scores['n_cases']} synthetic cases and both PDF types.")


if __name__ == "__main__":
    main()
