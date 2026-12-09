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
| `test_cards.py` | Tests for HTML card safety, text fallbacks, and FastAPI router | Track A |
| `test_reports.py` | Tests for report evidence, reminder eligibility, and the demo approval flow | Shared |
| `verify_summons.py` | Pure function that checks a summons report against OATH rows | Track B |
| `playbooks.py` | Plain-code date rules (Never Default + 75-day missed-hearing window) | Track B |
| `packets.py` | Builds cited PDF packets (`hearing_checklist`, `heat_log`) | Track B |
| `collect_oath.py` | Optional public replay collection and consent-scoped private operational collection | Track B |
| `test_deadlines.py` | Synthetic verifier, collector, deadline, PDF, and service regressions | Track B |
| `fixtures/oath_sample.json` | Recorded synthetic OATH-shaped rows and labelled cases | Track B |
| `test_oath_official_replay.py` | Optional local-only official-record-derived regressions | Track B |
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
printed loopback URL. Submit the prefilled synthetic summons report to see
the verification source, replay label, hearing date, and prepare-by date.
Propose the reminder, then approve it to create an event in the demo's local
app calendar. You can also propose, approve, and open a cited checklist PDF.

The preview uses the existing hearing and approval HTML fallbacks with a local
web shell. The reminder proposal and decision use the fixture's recorded replay
clock. Ledger actions and the calendar reset when the server stops. The demo
needs no live API or external calendar access.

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

Register the host's current watch provider and a separate file-backed outbox
with `configure_watch_provider(provider, event_ledger=ledger)` before enabling
the dispatch job. The same provider supplies authorized watches to
`GET /deadlines`. Pass the host's packet evidence resolvers to `build_router`
to enable factual hearing checklists and heat logs over HTTP.

### Summons report resolver

Install a server-side `configure_report_resolver(resolver)` before dispatching
`report.verified` and `report.contradicted`. The resolver receives
`(report_id, verification_id)` and returns `None` for missing or unauthorized
evidence. The event supplies those IDs and `kind="summons"`. If present,
`subject_key`, `check_id`, `official_status`, `result`, and `state` must match
the saved records. The handlers take ownership, proposer origin, and hearing
details from the resolver. Event fields such as `user_id`, `scope`, and
`hearing_date` have no effect on them.

| Resolver return key | Required trusted data |
|---|---|
| `report` | The saved report with matching `report_id`, `kind="summons"`, its current `state`, the authenticated owner's `user_id`, and the original summons identity and hearing-date claim accepted by `verify_summons`. Use `proposed_by="outside_ai"` for an outside AI. The handler also treats saved `origin="outside_ai"` and `channel="mcp"` as requiring manual approval. |
| `verification` | The saved `verify_summons` result with matching `report_id` and `verification_id`, `check_id="deadlines.summons@0.1.0"`, `ran_at`, and one OATH citation in `sources` with dataset `jz4z-kudi`, the verifier's `row_ref`, and the source `as_of`. Verified reminders require `result="verified"` and `official_status="agrees"`. Disagreement cards require `result="contradicted"` and `official_status="disagrees"`. |
| `hearing` | The cited row from the same trusted snapshot, wrapped as `{origin, dataset_id, as_of, row}`. Supply `origin="official_nyc_open_data"` and `dataset_id="jz4z-kudi"`. The row includes `ticket_number`, `hearing_date`, and the violation location fields when checking a BBL subject. For reminder eligibility it also supplies `hearing_status` and `hearing_result` if recorded. Carry the snapshot's `identifier_scheme` when used for protected tickets. |

Resolve and authorize the exact snapshot row in the host. Withhold missing,
ambiguous, or conflicting rows. The handlers recheck the report against the
row and bind it to the saved citation. The source snapshot time must equal the
citation's `as_of` and be at most 48 hours old at dispatch. The verification
must have run between that snapshot time and dispatch. Use timezone-bearing
timestamps for both. The local demo alone opts
into `allow_synthetic_replay=True` for the recorded synthetic row it serves.

Reminders require `NEW ISSUANCE` or `RESCHEDULED` with a blank or `NONE`
result. A `RESCHEDULED` row can also retain the previous `DEFAULTED` result.
Date-only rows and floating midnight placeholders yield all-day reminders that
remain eligible through the New York hearing date. An explicit floating time
is interpreted in `America/New_York` and must resolve to one future instant.
The ledger deduplicates concurrent reminder deliveries by owner, report, and
hearing occurrence (the all-day date or UTC start instant), including rechecks
with different verification IDs.
Disagreement cards contain the fixed OATH citation and no actions, and dedupe
by owner and report.

### Operational collection

Operational pages default to 85 rows and allow an explicit size of 1–200.
A run is limited to 100 lots, 10,000 rows per lot, 1,000 page requests before
transport retries, and 50,000 fetched rows. Truncated-by-budget, invalid, and
unconfirmed-empty lots contribute no rows and cannot justify removals. A
transport error, dataset-wide row limit, normalization collision, or source
publication change rejects the snapshot. The recorder or scheduler should
surface those failures and partial coverage. A date filter is pending an
explicit coverage contract because filtering can hide conflicting revisions.
`quality.building_row_limit_reached` counts still-authorized capped lots.
The optional `NYC_OPEN_DATA_APP_TOKEN` is read from the environment and sent
only as a header to the official endpoints.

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
| 4. Hearing cards use the missed date to start the 75-day period | Fixed | Both hearing card renderers measure the first-request period from mailing or hand delivery of the default decision. |
| 5. Fabricated heat data gets official citations | Fixed | The PDF proposal and download require an authorized heat-evidence resolver. User measurements are labelled as self-reported. The authenticated host must supply the resolver. |
| 6. Caller-asserted playbook inputs persist deadlines | Fixed | The tool previews only. Internal processing persists verified scoped evidence. Legacy direct writes cannot appear in reads or delivery. |
| Ticket case, punctuation, and spaces | Partially fixed | Raw comparison handles ASCII suffix case and the published 4-3-3 spacing, keeps leading zeros, and rejects collisions. Unconfirmed punctuation stays unsupported. Protected keys remain as issued. |
| Raw and protected scheme mismatches | Fixed | Known mismatches have an explicit error. Hosts must declare the scheme for protected data because different protected formats can look alike. |
| Multiple identifier schemes and secret rotation | Deferred with reason | Existing formats and secrets remain stable. Rotating without a consent-scoped migration risks lost deadlines and duplicate or suppressed notices. See Identifier lifecycle. |
| Older inactive record overrides a newer grant | Fixed | A later valid grant wins. Equal-time, unorderable, and recorded withdrawals remain fail-closed. |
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
