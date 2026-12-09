# deadlines

Team **Deadlines & Licences**. Track B development is on `deadlines-verification`.

Checks NYC OATH hearing summonses against official records, calculates hearing deadlines in plain Python, renders cited PDF checklists, and runs the shared **approval ledger** that every team uses before taking an action.

## File map (how to split work)

| File | What it does | Track |
|---|---|---|
| `service.py` | Connects our functions to the shared app host (keep this thin) | Shared |
| `schemas.py` | Data shapes shared across files (matches `plan/SHARED.md`) | Shared |
| `manifest.json` | Tells the platform what tools, checks, and data sources we own | Shared |
| `ledger.py` + `test_ledger.py` | Approval ledger: propose, preview hash, 15-min expiry, grants, Undo, kill switch | Track A |
| `ledger_executors.py` | Ledger-only local offline executors (`cal_`, `file_`, `log_`, `draft_`, pinned `handoff.open_url`) and Undo | Track A |
| `cards_render.py` | Stdlib card sanitization, summons masking, freshness checks, and plain-text fallbacks | Track A |
| `cards/approval.html` + `cards/hearing.html` | Self-contained MCP App HTML cards with strict CSP and zero network calls | Track A |
| `test_cards.py` | Tests for HTML card safety, text fallbacks, FastAPI router, and report handlers | Track A |
| `verify_summons.py` | Pure function that checks a summons report against OATH rows | Track B |
| `playbooks.py` | Plain-code date rules (Never Default + 75-day missed-hearing window) | Track B |
| `packets.py` | Builds cited PDF packets (`hearing_checklist`, `heat_log`) | Track B |
| `collect_oath.py` | Optional public replay collection and consent-scoped private operational collection | Track B |
| `test_deadlines.py` | Synthetic verifier, collector, deadline, PDF, and service regressions | Track B |
| `fixtures/oath_sample.json` | Recorded synthetic OATH-shaped rows and labelled cases | Track B |
| `test_oath_official_replay.py` | Optional local-only official-record-derived regressions | Track B |
| `replay.py` | Separate synthetic and independently labelled historical scoring | Track B |
| `sandbox_adapter.py`, `sandbox_worker.py`, `pdf_render.py` | Host E2B adapter, fixed offline worker and shared PDF renderer | Track B |
| `demo.py` | Offline loopback preview using the existing cards, ledger, and PDF approval | Demo |

## Run checks and tests locally

No packages or API keys are needed:

```bash
python scripts/check_modules.py
python scripts/test.py
```

Or run just this module's tests:

```bash
python -m unittest discover -s modules/deadlines -t modules/deadlines
```

Run the labelled synthetic evaluation with `python modules/deadlines/test_deadlines.py --replay-eval`.
The separate official-record-derived suite runs with
`python modules/deadlines/test_oath_official_replay.py`. It skips in a clean
checkout. To run it, use a locally authorized sanitized December 7 export at
`local-data/OATH_sanitized_snapshot_20261207.csv`. Exclude `/local-data/` in
`.git/info/exclude` and confirm with `git check-ignore -v -- local-data/` before
placing the export there. The suite checks the known snapshot and constructs
claims from its rows. Independently labelled historical evaluation remains pending.

The DST tests always exercise known New York boundary cases. An additional
comparison against IANA data runs when `America/New_York` is available to
Python's `zoneinfo`.

## Local demo

Run `python modules/deadlines/demo.py` from the repository root and open the
printed loopback URL. Submit the default synthetic summons report to see
the verification source, replay label, hearing date, and prepare-by date.
Propose the reminder, then approve it to create an event in the demo's local
app calendar. You can also propose, approve, and open a cited checklist PDF.

The preview uses the existing hearing and approval HTML fallbacks with a local
web shell. The fixture uses its recorded replay clock. Ledger actions and the
calendar use in-memory state and reset when the server stops. The demo needs
no live API or external calendar access.

Choose **No matching row** or **Stale fixture** to see an unverifiable result.
Override the claimed date with **Recorded fixture** selected to see a
contradiction. **Urgent hearing simulation** shows an overdue preparation
date for a hearing still ahead. **Recorded reschedule** uses the revised
hearing date from its fixture. Reject a proposed reminder to leave the demo
calendar empty, or approve one and use **Undo reminder** to remove its event.

## Host integration

Keep the following functions behind the authenticated host. Resolve user IDs,
watch consent, and evidence from trusted sources before calling them.

| Function | Inputs and result |
|---|---|
| `verify_summons(report, inputs)` | Compares an exact summons and hearing date against a bounded snapshot. Supply `as_of`, the identifier scheme for protected data, and a replay clock when applicable. A date match alone does not establish a building association. |
| `collect_operational(watches, key_secret=..., page_size=...)` | Uses trusted individually owned watches, optionally provided by a callable resolved before and after collection. Returns a private snapshot with `complete_bbls` and per-lot `incomplete_bbls` reason codes. Keep the snapshot and coverage details inside the host. |
| `run_overnight_checks(snapshot, watches, now=..., key_secret=..., default_notices=..., holiday_calendar=...)` | Persists verified evidence for current consent. Trusted notice records are keyed by `(user_id, key_hash)` and bound to the hearing and owner. Consume `changes`, `unknown_defaults`, and failure status separately. |
| `run_playbook(...)` and `deadlines_for(...)` | The public playbook returns a preview. The reader returns fresh authorized rows and reports when stale rows were withheld. Do not use previews as packet or persistence evidence. |
| `reserve_deadline_events(...)`, `reserve_missed_hearing_notifications(...)`, `dispatch_deadline_event(...)` | Reservation leases an event for five minutes. Dispatch revalidates consent, evidence, revision, and lease. The adapter must route `deadline.due`, `missed_hearing_notification`, and the non-deadline `default_notice_missing` alert. |
| `withdraw_watch_consent(user_id, bbl, now=...)` | Removes watch-derived deadline and pending alert data for the specified owner and lot. Its timestamp also fences off older consent records. Opaque delivery IDs may remain for deduplication. |
| `render_packet(...)` and `approved_packet_pdf(...)` | The host supplies authorized evidence resolvers for factual hearing and heat-log data. On download, re-resolve the approved evidence against current consent and authoritative records. Changed evidence or PDF bytes require a new approval. |

Operational pages default to 85 rows and allow an explicit size of 1–200.
A run is limited to 100 lots, 10,000 rows per lot, 1,000 page requests before
transport retries, and 50,000 fetched rows. Truncated-by-budget, invalid, and
unconfirmed-empty lots contribute no rows and cannot justify removals. A
transport error, dataset-wide row limit, normalization collision, or source
publication change rejects the snapshot. The recorder or scheduler should
surface those failures and partial coverage. A date filter is pending an
explicit coverage contract because filtering can hide conflicting revisions.
An `invalid_page` result discards the entire lot, including valid rows from
its other pages. This avoids acting on an incomplete picture of conflicting
tickets, at the cost of suppressing new findings for that lot when one row is
bad. Other lots remain usable. Existing lot deadlines age out normally.
`quality.building_row_limit_reached` counts still-authorized capped lots.
The optional `NYC_OPEN_DATA_APP_TOKEN` is read from the environment and sent
only as a header to the official endpoints.

`python modules/deadlines/collect_oath.py --last-successful` inspects the last
atomically saved public replay file offline. It reports `missing`, `invalid`,
`stale`, or `available`, with separate publisher and fetch timestamps. A
failed request leaves the saved file alone. `available` means the saved
publication is within the freshness window. The saved file always remains
`public_replay`, and the operational runner rejects it. The shared recorder
owns operational retention and `source.health` failure reporting. Keep the
last successful version with its original publisher timestamp and coverage;
never issue a new coverage attestation or removal based on a failed run.

Provide `default_notices` as the full current mapping for the authorized
watched scope on each run. In a supplied mapping, omitting a previously known
key or setting it to `None` withdraws its evidence. Use `{}` only after a
successful lookup that confirms no current notices. Omit the argument or
pass `None` when the lookup is unavailable. A stored deadline for the same
confirmed default keeps its original freshness limit. No new notice deadline
or missing-notice alert is queued from the unavailable input, and revised or
conflicting OATH evidence can still withhold an obsolete deadline. The runner
returns `notice_snapshot_status: "unavailable"` when this affects a default.

## Deadline state and delivery guarantees

| Evidence transition | Effect |
|---|---|
| First qualifying observation | Creates a consent-scoped deadline. An urgent hearing is eligible through its New York hearing day, even if preparation is overdue. |
| Newer confirmed hearing or trusted notice revision | Updates or reschedules the deadline and retires obsolete undelivered leases. Notice corrections use their trusted recording time. |
| Missing from attested complete coverage | Withholds the old deadline and reports `removed`. Missing rows in an incomplete lot do not change it. |
| Conflicting or insufficient evidence | Withholds the old deadline and reports `needs_review`. The same or an older conflicting publication cannot revive a preparation deadline. |
| Later trusted evidence resolves the issue | Restores the deadline and reports the update. Delivered event IDs still deduplicate the same run. |
| Consent withdrawal or stale evidence | Prevents dispatch. A withdrawal clears scoped rows, while stale data stays unavailable as current guidance until refreshed. |

The deadline store uses SQLite 3.24 or later with JSON1 available. Schema
version 1 initializes or migrates a version-zero database atomically. Regular
opens check the version without starting a migration write transaction.
Trusted timestamps use fixed-width UTC text with microseconds. Legacy direct
deadline rows remain quarantined on disk, and any migrated pre-consent watch
rows have no current consent grant.
[SQLite UPSERT compatibility](https://www.sqlite.org/lang_upsert.html) ·
[SQLite JSON support](https://www.sqlite.org/json1.html)

Dispatch holds a SQLite write transaction during durable acceptance to
serialize publication with local withdrawal and evidence changes. Keep
`accept` bounded and do not reenter deadline storage. A slow adapter can
block other writers until SQLite's 15-second busy timeout. The deadline store
does not enable WAL automatically. Review sidecar retention, backups, and
secure deletion before enabling it on a deployed store. The sink must deduplicate by
`event_id` and acknowledge only after durable acceptance. A process failure
after acceptance and before acknowledgement can result in a retry of the
same ID. The deadline card follows the once-per-summons specification. The
separate missing-notice alert is deduplicated per observed hearing.

### Identifier lifecycle

Raw summons numbers, per-snapshot public aliases, private operational HMAC
aliases, and stored deadline hashes are distinct. The collector and runner
secrets must be stable across runs and stored outside the repository. Keying
a notice lookup requires the same deadline hash as the runner. Changing
either secret without a migration creates new identifiers and can strand
deadline or notification state. Before rotation, agree on versioned lookup
and a consent-scoped rekey or backfill, migrate notice and deduplication
references, and verify outstanding leases and withdrawal fences. Existing
aliases cannot be reversed. Confirm that an authorized source can supply
the original identifiers or a trusted mapping before planning migration.

`operational_ticket_alias` hashes case-sensitive ticket text. When matching
user input to a known canonical uppercase OATH record, preserve leading
zeros, trim outer whitespace, remove only the supported 4-3-3 ASCII spaces,
and uppercase the ASCII suffix before hashing with the collector key. Do not
remove arbitrary punctuation or normalize existing protected identifiers.
Where an older protected key was minted from a different source spelling,
resolve it using that exact spelling or a trusted mapping.

### Remaining integration limits

- Assign an owner for the reviewed legal-holiday calendar and its coverage.
  A missing or exhausted calendar yields `UNKNOWN`. Configure IANA time
  zone data on deployed hosts and verify the SQLite runtime there.
- Coordinate the Track A hearing-card copy and recipient policy. A building
  watch does not prove the user is the respondent. The host must establish
  that relationship before routing person-specific reopening guidance.
- Supply the packet resolvers, alert routing, and monitoring for stale or
  failed collection. Operational host, scheduler, and external sink
  behavior was not validated by the offline demo.

### E2B execution and sponsor handoff

The module implements a fixed, deterministic E2B worker. Automated tests
exercise that worker through a mocked SDK boundary. A live E2B run on
synthetic input was recorded on December 7, 2026; see the
[Track B validation record](TRACK_B_VALIDATION.md) for evidence. The offline
demo and repository tests need no SDK or key.

- Install the audited SDK in the **host** environment with
  `python -m pip install e2b==2.67.1`.
  Configure its host-only `E2B_API_KEY` and set
  `NYC_DEADLINES_E2B_EVAL_TEMPLATE` and `NYC_DEADLINES_E2B_PDF_TEMPLATE` to
  immutable IDs for the reviewed `nyc-eval` and `nyc-pdf` templates. The
  adapter refuses SDKs that lack explicit outbound and public-ingress controls.
- Invoke `python modules/deadlines/sandbox_adapter.py --live-smoke` only with
  authorized templates and budget. It starts four fresh jobs for a synthetic
  check, labelled replay, and the two English PDFs. Each job disables internet
  and public inbound traffic, uploads only allowlisted pure source files and
  bounded data, and attempts cleanup on every exit. CPU, memory, file size,
  SDK calls and sandbox lifetime are bounded. Lifecycle logs contain IDs,
  timestamps and hashes, with `est_cost` unavailable until the host supplies
  billing rates. A timed-out create or failed kill relies on the provider TTL.
- The owner's `verify_report` path authenticates the report and selects its
  authorized protected OATH snapshot. Call `E2BDeadlines.verify(report, inputs)`
  with explicit `now`, publisher `as_of`, and a protected `identifier_scheme`.
  The adapter projects only matching rows, replaces ticket aliases and BBLs
  with job-local values, and returns a schema-checked `Verification`. Its
  display row references are ephemeral. The host keeps the trusted evidence
  reference. The result's host-generated `sandbox_run_id` matches the
  lifecycle log's `job_id`.
  On `SandboxError`, report unavailable or unverifiable, emit no verified
  event, and create no side effects. Never silently rerun on a different
  dataset. `verify_fixture(case_id)` and `evaluate_synthetic()` use only the
  checked-in synthetic bundle.
- Pass `adapter.render_pdf` as `render_in_sandbox` to
  `approved_packet_pdf(action_id, user_id=..., ledger=..., ...)`. The host
  must still provide the authorized hearing or heat resolver and trusted
  clock. The worker receives a projected PDF recipe. The host compares the
  returned bytes with the approved packet. Failed or mismatched renders must
  not be delivered. The local renderer remains the explicit offline path.
- Keep the Track A verified-report event, authenticated approval and Undo,
  and the owner's Deep Agents pause/resume hook. Use the approved plan hash,
  authenticated user and ledger receipt, and have the scheduler acknowledge
  only durable acceptance through the event-bus adapter. Bedrock may help
  shared intake or explanation under the module-tagged profile. Verification,
  dates, consent and approvals stay deterministic.
- The owner deploys the AWS storage adapters. DynamoDB needs conditional
  updates for consent fences, evidence revisions, action hashes, lease tokens
  and durable event IDs. S3 stores only authorized digest-bound packet bytes
  and owner-managed recorder snapshots in private module prefixes. Recheck
  ownership, consent, approval and freshness before serving a packet. Use the
  host's IAM, encryption and retention policy. The local SQLite store is the
  exercised implementation. There is no live DynamoDB, S3 or Bedrock claim.

For authorized template owners, build from the reviewed Dockerfile and pin
the resulting Linux image by registry digest. Review the image for Python
3.11+, a non-root runtime user, a writable `/tmp`, and the absence of keys,
project data and startup scripts. Use an owner-approved registry and team.
In the authorized build environment, create the two role templates as follows,
substituting the approved image references and recording the returned IDs.

```python
from e2b import Template

images = {
    "nyc-eval:deadlines-v1": "<approved-eval-image>@sha256:<digest>",
    "nyc-pdf:deadlines-v1": "<approved-pdf-image>@sha256:<digest>",
}
for name, image in images.items():
    result = Template.build(Template().from_image(image), name=name,
                            cpu_count=2, memory_mb=1024)
    print(name, result.template_id)
```

Configure the returned immutable IDs on the host and keep the registry digest
and build records alongside them. Give the job templates no IAM identities,
credentials, MCP servers or shared volumes. Run the smoke test before enabling
live routing. The renderer supports English, Spanish and Simplified Chinese
hearing checklists and heat logs. Translated copy still needs bilingual legal
review, the approval UI must surface the translation review flag, and the
owner and Track A must coordinate before enabling delivery on the shared
template.

| Requirement | Status | Remaining integration |
|---|---|---|
| Verification, Never Default, missed-hearing guidance, privacy fences, deadline events, consent withdrawal | Implemented and tested locally | Owner routes authenticated reports, consent, overnight jobs, alerts, and durable bus acceptance. Chris coordinates shared hearing-card wording and respondent policy. |
| Synthetic scores and poisoned reports | Implemented and tested locally | 50 synthetic cases, with 15 verified, 16 contradicted and 19 unverifiable. Precision and recall are 100% for each state. The 12 poisoned pairs exercise local guardrails. Owner adds them to the shared attack suite. |
| Publisher snapshot replay | Implemented and tested locally | Three optional official-record-derived regression checks use the December 7 export. The checks do not supply independent labels or longitudinal history. |
| Independent historical scores and lead time | Blocked by missing data | CLI and simulation are tested offline. Owner supplies the reviewed evidence below. |
| E2B verification, synthetic replay and English hearing/heat PDFs | Implemented; live-tested on synthetic input | Host routing, production template IDs, and lifecycle log monitoring remain. |
| Shared multilingual PDF rendering | Implemented; live-tested on synthetic input | Bilingual legal review remains. Surface the translation review flag in the approval UI; owner and Track A coordinate before enabling shared-template delivery. |
| Live OATH operations and retained snapshots | Requires host integration | Track B tests bounded collection and fallback offline. Owner supplies the recorder, consent lookup, storage and `source.health` monitoring. Prior live 429/503 errors remain unverified this session. |
| Deep Agents, Bedrock, DynamoDB and S3 | Requires host integration | Owner wires interrupt/resume and checkpoints, module-tagged inference with caps, durable conditional writes, and private artifact storage. The demo exercises the local ledger and calendar. |

### Independently labelled historical evaluation

`python modules/deadlines/replay.py <local-history-bundle.json>` scores a
separate host-reviewed bundle with `origin: "official_history"` and
`dataset_id: "jz4z-kudi"`. Each of 50–500 unique cases supplies the protected
report, an independently established `expected_result`, and opaque
`label_ref` and `labelled_at` evidence. Its `inputs` include protected
`oath_rows`, `identifier_scheme`, `snapshot_ref`, publisher `as_of`, actual
`captured_at`, and the replay `now`, in that order. References resolve to
auditable evidence kept outside Git. The pipeline validates shape and clocks.
The owner still verifies that the rows, timestamps, and labels are genuine.
Use `python modules/deadlines/replay.py --lead-time <local-lead-time-bundle.json>`
for first detection under historical overnight rules. The bundle has
`origin: "official_history"`, `dataset_id: "jz4z-kudi"`, authorized `watches`,
`frames` with `snapshot_ref`, replay `now`, and `snapshot`, and `labels` with
`user_id`, protected `ticket_number`, `hearing_on`, `label_ref`, and `labelled_at`.
Supply at least two distinct actual captures in the collector's private
operational format, with original `as_of`, `fetch_started_at`, `fetched_at`,
coverage, and the same protected identifier scheme across captures and labels.
Use archived consent and independently documented hearing dates covering
the observation window. Keep the bundle outside Git. The replay writes only
to an in-memory database and reports first detection and median lead time.
Delivery timing requires separate durable delivery receipts.

The single local CSV supplies official-record-derived regression coverage.
Independent scores require the labelled history bundle and lead-time evidence
requires repeated captures. Both remain pending.

## PR #3 review resolution

This table reconciles [Chris's original review](https://github.com/Jiefeng8/nyc-module-kit/pull/3#issuecomment-7495371391)
against the local reconciliation with `af9ca17`. The fork's `food-carts`
tip after PR #5 changed CI configuration and group membership. It is a
separate integration target.

| Finding | Status | Resolution or next decision |
|---|---|---|
| PR description still reads as a draft and lists implemented safeguards as pending | Requires coordination | Update the PR description after reconciling the fork and confirming what the authenticated host actually wires. |
| 1. Late discovery and same-day hearings lose reminders | Fixed | Preparation may be overdue while the hearing remains actionable. Delivery ends after the hearing date in New York. Regressions exercise late discovery, same-day delivery, midnight, and deduplication. |
| 2. Rescheduled hearings with an earlier default lose reminders | Fixed | The observed `RESCHEDULED` and `DEFAULTED` pair qualifies for preparation. Unfamiliar and contradictory pairs remain ineligible. |
| 3. Missing or conflicting summonses silently disappear | Fixed | The runner returns `removed` or `needs_review`, retires obsolete leases, and requires attested coverage for absence. The host still needs to display these changes. |
| 3. Borough formatting can incorrectly imply completeness | Partially fixed | Case-normalized borough queries include both Staten Island spellings. Empty or invalid lot responses cannot imply completeness. A publisher format outside the recognized values can still affect recall. |
| 4. No conditional one-year guidance after the 75-day period | Fixed | The playbook distinguishes the first-request clock from the conditional late path and leaves the exact late filing date `UNKNOWN`. Express exceptions and eligibility decisions are left to OATH. |
| 4. No alert when a default notice date is unknown | Fixed | A fresh confirmed default can queue a deduplicated check-your-notice event with no invented deadline. The adapter still needs to render it. |
| 4. Hearing cards use the missed date to start the 75-day period | Requires coordination | Track A should update `cards_render.py` and `cards/hearing.html` to use mailing or hand delivery of the default decision. |
| 5. Fabricated heat data gets official citations | Fixed | The PDF proposal and download require an authorized heat-evidence resolver. User measurements are labelled as self-reported. The authenticated host must supply the resolver. |
| 6. Caller-asserted playbook inputs persist deadlines | Fixed | The tool previews only. Internal processing persists verified scoped evidence. Legacy direct writes cannot appear in reads or delivery. |
| Ticket case, punctuation, and spaces | Partially fixed | Raw comparison handles ASCII suffix case and the published 4-3-3 spacing, keeps leading zeros, and rejects collisions. Unconfirmed punctuation stays unsupported. Protected keys remain as issued. |
| Raw and protected scheme mismatches | Fixed | Known mismatches have an explicit error. Hosts must declare the scheme for protected data because different protected formats can look alike. |
| Multiple identifier schemes and secret rotation | Deferred with reason | Existing formats and secrets remain stable. Rotating without a consent-scoped migration risks lost deadlines and duplicate or suppressed notices. See Identifier lifecycle. |
| Older inactive record overrides a newer grant | Fixed | A later valid grant wins. Equal-time, unorderable, and recorded withdrawals remain fail-closed. |
| Latest review: omitted notice input can resemble a withdrawal | Fixed | `None` means the feed is unavailable, while a supplied mapping replaces the whole authorized notice set. Regressions cover withdrawal, freshness, and superseding OATH evidence. |
| Latest review: canonical spelling before operational hashing | Fixed | See Identifier lifecycle. The existing case-sensitive alias scheme and protected keys remain unchanged. |
| Latest review: a malformed row can suppress a whole lot | Deferred with reason | `invalid_page` isolates the lot. Publishing only its readable rows could hide conflicting rows for the same ticket. |
| Operational collection with no consenting owner | Fixed | Empty owner sets are excluded before fetching. The recorder rechecks both consent and publisher revision before returning. |
| Repeat defaults on one summons | Fixed | Existing deduplication matches the specification's once-per-summons deadline card. The regression checks the second default does not create a duplicate. Changing that contract requires a product decision. |
| Building watchers may not be respondents | Requires coordination | Agree on audience and role validation before exposing person-specific guidance. The building watch alone proves no respondent relationship. |
| Brittle operational pagination and broad history | Partially fixed | Bounded configurable pages and per-lot coverage isolate incomplete results. API or publisher-level failure still rejects the run. Defer a date window until its coverage semantics are agreed. |
| Slow bus call blocks database writers | Deferred with reason | The lock currently protects the acceptance/revocation boundary. Prefer a transactional outbox with a versioned downstream acceptance and revocation contract. Moving the call outside the lock by itself reintroduces a race. |
| Freshness cutoff is silent during scheduler outage | Partially fixed | Queries report when stale rows were withheld and collection returns actionable failures or coverage reasons. The host still needs scheduler and collection monitoring. |
| No owned holiday calendar | Requires coordination | The host must supply reviewed, versioned coverage. Weekend and holiday extension stops with `UNKNOWN` when coverage ends. |
| Windows time zone database and fallback | Partially fixed | Boundary regressions cover DST and explicit offsets, with a reference comparison when IANA data is installed. Production should supply updated IANA data. |
| Targetless SQLite upserts require SQLite 3.35+ | Fixed | Conflict targets use the tables' declared keys. The deadline store still requires SQLite 3.24+ with JSON1. AWS runtime verification remains a deployment task. |
| Approved hearing PDFs can outlive the evidence | Fixed | Download denies stale, changed, or unauthorized evidence and checks the approved PDF digest. The host must re-resolve the evidence. |
| Optional real-data replay is skipped elsewhere and has a fixed count | Fixed | The README marks the exact export check as local-only and lists the standalone command. The fixed count identifies that snapshot. No official rows are distributed. |
| `local-data/` is absent from shared `.gitignore` | Partially fixed | This checkout uses `.git/info/exclude`. The README documents the setup and verification. A shared ignore rule would need agreement from the repository owners. |
| Official-record-derived replay cannot detect raw formatting or measure accuracy | Partially fixed | Synthetic tests exercise raw normalization and collisions. Derived claims check behavior only. An independently labelled historical evaluation remains outstanding. |
| Missing late, same-day, rescheduled, normalization, consent, repeat-default, and withholding tests | Fixed | Synthetic tests cover each case, including rejection of unauthorized or superseded dispatch. |
| Missing key-rotation test | Deferred with reason | Add migration, recovery, and duplicate-delivery tests when a versioned key lifecycle is implemented. |
| Missing calendar-boundary and DST comparison tests | Fixed | Tests cover coverage ending during an extension and compare fallback dates around both DST transitions when IANA data is present. |
| Missing long PDF URL regression | Fixed | The regression checks full URI annotations, page bounds, and cross-reference offsets across pages. |
| Missing 75-day-to-one-year regression | Fixed | The elapsed-window test checks the conditional route and its unknown exact filing date. |
| PR size makes review difficult | Deferred with reason | Keep existing history intact. Reconciliation needs a coordinated review of overlapping fork changes. Split future changes by collector, verifier, storage, dispatch, and packet boundary. |
| Shared helpers are private and coupled across modules | Deferred with reason | An extraction touches approval, storage, and collector paths. Define a small typed boundary and migrate one caller at a time after integration coverage is in place. |
| Deadline transition logic lacks documentation | Fixed | The store docstring and transition table explain ordering, review fences, and lease invalidation. |
| Timestamp ordering depends on text format | Deferred with reason | Writers use fixed-width UTC text today. An integer migration must preserve ordering of legacy empty values, notice revisions, lease comparisons, and withdrawal fences. |
| Migrations run on every database open | Fixed | One atomic versioned migration, with a regression that reads an initialized store while another connection holds the write lock. |
| Operational interfaces lack documentation | Fixed | Host integration and delivery contracts are documented here. Publication into shared tool interfaces remains a host decision. |
| PDF URLs break and overflow | Fixed | Links render on dedicated lines with intact clickable destinations. Long visible labels are shortened to fit the page. Previously approved PDF bytes may need a fresh approval. |
| `IncompleteRead` escapes collection | Fixed | It produces a bounded retry and sanitized failure without returning partial bytes. |
| Preparation interval appears configurable but the production playbook hardcodes seven days | Fixed | Both paths use a shared default. The planning helper accepts an explicit experiment interval, while the production playbook retains its fixed seven-day policy. |
| Import fallback can hide real import errors | Deferred with reason | Narrow the fallback during a coordinated import-boundary cleanup, with both direct-script and package imports under test. |
| ASCII-only PDF rendering | Deferred with reason | Only the reviewed English templates are supported. Additional languages need font embedding, encoding tests, and reviewed translations. |

## Key rules to remember

1. **All code stays in `modules/deadlines/`.** The repo bot blocks PRs that edit files outside this folder.
2. **Dates come from plain Python, never an LLM.** Missing or bad dates return `UNKNOWN`.
3. **Never submit forms or pay anything.** Filings are hand-off links for the user.
4. **Drop personal names and photos.** Never store `respondent_last_name` or raw photos.
5. **Keep top-level imports standard-library + `foundation/` only** so GitHub CI passes without installing packages.
