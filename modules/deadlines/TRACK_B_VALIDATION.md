# Track B validation and integration

## Live E2B evidence

On December 7, 2026, four fresh sandboxes on the reviewed private
`nyc-eval:deadlines-v1` and `nyc-pdf:deadlines-v1` templates passed fixture
verification, all 50 synthetic replay cases, and byte-for-byte checks of the
English hearing checklist and heat log. E2B reported outbound access and public
ingress disabled. Guest checks confirmed UID 10001 and the absence of E2B and
OATH keys. Provider events confirmed creation and termination for all four.
The final inventory had zero running or paused sandboxes.

Two subsequent jobs reused `nyc-pdf:deadlines-v1`. The Spanish heat log and
Simplified Chinese checklist matched their locally approved digests. Both jobs
passed isolation and cleanup checks. All cloud inputs were synthetic.
[E2B setup](e2b_templates/SETUP.md) documents the definitions, SDK pin and
four-job command. To reproduce the localized checks, propose the two synthetic
packets with `lang="es"` and `lang="zh"`, approve their plan hashes, and pass
`E2BDeadlines.render_pdf` to `approved_packet_pdf`. Check returned bytes
against the approved digest and verify termination in the E2B inventory.

## Localized PDFs

Install the optional host extractor with
`python -m pip install -r modules/deadlines/pdf-requirements.txt`. Use the
exact font files from the [template definitions](e2b_templates/SETUP.md).
On Windows, install the dependency in the Python environment that starts the
demo. Store `DejaVuSans.ttf` and `NotoSansCJK-Regular.ttc` in
`%LOCALAPPDATA%\nyc-module-kit\deadlines\pdf-fonts` so they remain available
after a restart. On Debian the standard font paths work automatically. Use
`NYC_DEADLINES_PDF_FONT_DIR` to override the directory on either platform.
Extract the files from the pinned Debian packages and keep
their license files. The host checks both digests and uploads only the
selected glyph outlines and projected text. The worker embeds the Type 3
subsets and Unicode mappings without adding packages to the template.

English retains its renderer and digest format. Spanish (`es`) and Simplified
Chinese (`zh`) preserve citations, links, data values and replay labels.
They display review notices on every page, and bilingual legal review is
required before public delivery. Approval binds the language, projected
facts and exact bytes. On download, hearing evidence must still be authorized
and fresh and heat evidence must still match the consented sources.

For actual output tests, install `pymupdf==2.2` in the test environment and set
the font directory described above. Run
`python -m unittest discover -s modules/deadlines -p test_pdf_locale.py`.
This rasterizes the output, extracts Unicode text and checks links and page
boundaries. Structure and approval checks also run without the optional tools.

## Requirements and security audit

| Requirement | State | Evidence and boundary |
|---|---|---|
| Summons verification, provenance and protected matching | Implemented and live-tested on synthetic input | Exact ticket/date, optional lot match, collisions, identifier scheme, stale and conflicting evidence. Owner wires authenticated intake and the verified-report event. |
| Never Default, urgent/rescheduled hearings, calendar and missed hearing | Implemented and locally tested | New York dates and reviewed holiday coverage. Actual preparation date retained. Later reopening is conditional. An unknown notice date gives a deduplicated alert and no numeric deadline. Missed-hearing delivery deduplicates per summons. |
| Overnight OATH collection and retention | Implemented with mocked dependencies | Bounded pages, payloads, request timeouts and transport retries; app token in a nonredirected header. Incomplete, invalid and uncertain empty lots cannot attest withdrawal. Publisher time controls freshness. Atomic public replay saves preserve original clocks and scope. The local last-successful reader returned missing. No live collection was retried. |
| Deadline actions and consent | Implemented and locally tested | Public playbooks preview only. Private writes require protected evidence and scoped consent. Revision and withdrawal fences guard lease and dispatch. The host must provide durable idempotent event acceptance. |
| Ledger, standing permissions, Undo, pause, shared cards | Requires teammate integration | Local approval and Undo exercised; shared routes, cards and checkpoint plumbing are owned by Track A and the host. |
| English and localized PDFs | Implemented and live-tested on synthetic input | Both English kinds and two localized E2B jobs. Real-font local tests cover both localized languages and both kinds. Public translated copy still needs bilingual legal review. |
| Labelled synthetic evaluation and poisoned reports | Implemented and locally tested | Fifty synthetic cases (15 verified, 16 contradicted, 19 unverifiable) had 100% precision and recall per state. Twelve poisoned pairs exercised state and side-effect guards. The shared attack suite remains an owner dependency. |
| Official-record-derived regressions | Implemented and locally tested | Local 4,823-row export supports controlled claims and missing, stale, conflicting and rescheduled scenarios. It has one publication day and one export day. |
| Historical accuracy and lead time | Requires independently reviewed evidence | See [historical workflow](HISTORICAL_EVALUATION.md). |
| Deep Agents and AWS | Requires owner infrastructure | Real pause/resume checkpointer, module-tagged Bedrock intake/wording, conditional DynamoDB and private S3 are host responsibilities. Dates, evidence, consent and approval remain deterministic. |
| Automatic legal filing, payments and optional vendor/licence playbooks | Outside the approved must-ship scope | Use official links and a user-controlled handoff. |

## Shared integration handoff

- Chris and the owner register the existing pure manifest handler and route
  authenticated reports and authorized protected OATH snapshots through
  `E2BDeadlines.verify`. Publish `report.verified` only for a verified
  result, then call `on_report_verified` with trusted user, date and
  verification ID. Test that stale, conflicting and failed checks propose nothing.
- Route `render_packet(..., lang=..., resolve_hearing_evidence=...,
  resolve_heat_evidence=...)` using the authenticated user. Download only via
  `approved_packet_pdf(..., render_in_sandbox=adapter.render_pdf)` with the
  trusted resolvers. Approval UI should surface the translation review flag.
  Test a changed language, changed evidence, withdrawn consent and wrong owner.
- The owner supplies the private recorder and consent lookup. Pass authorized
  scope to `collect_operational` and `run_overnight_checks`. Use
  `default_notices=None` for unavailability and a full mapping for a
  successful lookup. Surface `source.health` failures. Reserve events and
  use `dispatch_deadline_event` with durable acceptance and event-ID dedup.
  Call `withdraw_watch_consent` on withdrawal and test old leases after it.
- Wire Deep Agents pause and resume to authenticated ledger receipts.
  Configure conditional DynamoDB writes and private, digest-bound S3
  downloads. Verify retry, restart, duplicate delivery and withdrawal races
  against the deployed adapters before enabling automation.

## 90-second demo

Run `python modules/deadlines/demo.py` and open the printed loopback URL.
Submit the recorded fixture and show the citation, replay label and
preparation date. Switch to urgent and rescheduled views. Reject a reminder,
submit again, then approve and Undo a fresh reminder. Show the missed-hearing
simulation with an unknown notice date and the official reopening link.
Return to the recorded fixture, choose a localized checklist, propose it and
download after approval. Close with the live E2B results above. The browser
demo is a local synthetic replay.
