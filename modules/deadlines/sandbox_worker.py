"""Fixed offline entry point. The adapter uploads only pure modules and JSON data."""

import json
from pathlib import Path

if __package__:
    from . import pdf_render, replay, verify_summons
else:
    import pdf_render
    import replay
    import verify_summons


MAX_INPUT_BYTES = 512 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024


def run_job(job, fixture=None):
    if not isinstance(job, dict):
        raise ValueError("Invalid sandbox job.")
    operation = job.get("operation")
    if operation == "verify" and set(job) == {"operation", "report", "inputs"}:
        return verify_summons.verify_summons(job["report"], job["inputs"])
    if operation == "fixture" and set(job) == {"operation", "case_id"}:
        case = next(case for case in fixture["cases"] if case["fixture_id"] == job["case_id"])
        return verify_summons.verify_summons(case["report"], replay._replay_inputs(fixture, case))
    if operation == "replay" and set(job) == {"operation"}:
        return replay.evaluate_synthetic_replay(fixture)
    if operation == "pdf" and set(job) == {"operation", "lines", "glyphs", "lang"}:
        return pdf_render.build_localized_pdf(job["lines"], job["glyphs"], job["lang"])
    if operation == "pdf" and set(job) == {"operation", "title", "lines", "notice"}:
        title, lines, notice = job["title"], job["lines"], job["notice"]
        if (title not in ("Hearing checklist", "Heat log") or notice != "Unofficial summary of public records"
            or not isinstance(lines, list) or not 1 <= len(lines) <= 2000
            or any(not isinstance(line, str) or not line.isascii() or len(line) > 300 for line in lines)):
            raise ValueError("Invalid PDF recipe.")
        return pdf_render.build_pdf(title, lines, notice)
    raise ValueError("Unsupported sandbox job.")


def _read_json(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("Oversized sandbox input.")
    return json.loads(raw)


def main():
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT_BYTES,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    job = _read_json(Path("input.json"))
    fixture = _read_json(Path("fixture.json")) if job.get("operation") in ("fixture", "replay") else None
    result = run_job(job, fixture)
    raw = result if isinstance(result, bytes) else json.dumps(result, allow_nan=False).encode("ascii")
    if len(raw) > MAX_OUTPUT_BYTES:
        raise ValueError("Oversized sandbox result.")
    Path("output").write_bytes(raw)


if __name__ == "__main__":
    main()
