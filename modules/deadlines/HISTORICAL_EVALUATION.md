# Independent OATH evaluation

The local December 7 export contains 4,823 privacy-sanitized rows from
`jz4z-kudi`, with a December 4 publisher date and snapshot-only aliases.
It does not provide exact observation timestamps, cross-capture identifiers,
archived consent, independently sourced report claims or adjudicated labels.
The official-record-derived tests use constructed claims and modeled clock
bounds for regression coverage. Synthetic and official-record-derived outputs
remain separate from historical metrics.

## Human labeling and scoring

1. Have the recorder owner export at least 50 privacy-minimized cases from
   authenticated historical reports and dated publisher captures. Preserve
   original publication, capture and replay-clock instants. Use existing
   protected ticket identifiers and store private evidence in the owner archive.
2. Select verified, contradicted and unverifiable candidates, including
   reviewed false, stale and duplicate perturbations from real history.
   Document the source and construction of each perturbation. Have a reviewer
   inspect the report and publisher snapshot without seeing the verifier output.
3. Label each case according to what the evidence could establish at the replay
   clock. A clean exact match with consistent date and requested lot supports
   verified. A clean exact match with a different date supports contradicted.
   Missing, stale, conflicting or unsupported evidence stays unverifiable.
   Store the label, actual label time and an opaque reference to the reviewed
   evidence. Resolve disagreement with a second reviewer before freezing the
   bundle and before running the scorer.
4. Keep the bundle outside Git. The JSON root uses `origin: "official_history"`,
   `dataset_id: "jz4z-kudi"`, and `cases`. Each case contains an opaque unique
   `fixture_id`, a protected `report`, `expected_result`, `label_ref`,
   `labelled_at`, and `inputs`. Inputs require protected `oath_rows`,
   `identifier_scheme`, `snapshot_ref`, `as_of`, `captured_at` and `now`.
   Use real offset-aware instants. Keep original identifiers and names out of
   the bundle and check that even opaque IDs contain no raw identifiers.
5. Run `python modules/deadlines/replay.py <reviewed-history.json>`. Publish
   per-state confusion counts, precision and recall, with undefined
   denominators marked as unavailable. Review verified precision against 90%.
   Explain sample scope, date range and exclusions alongside the results.

## Lead time

Obtain at least two distinct dated private operational captures during the
period of interest with consistent protected keys and lot coverage. Record
each publisher time, fetch start and actual capture time. Include owner-approved
archived consent at each simulated run and independently established hearing
dates and label references. One photo, export or current snapshot cannot
establish when a hearing first became detectable.

The JSON root uses the same origin and dataset plus `frames` and `labels`.
Each frame has an opaque `snapshot_ref`, `now`, and `snapshot` in the private
operational collector format. Use a top-level `watches` only for stable
consent, or put an archived `watches` list on every frame. Each label supplies
`user_id`, protected `ticket_number`, `hearing_on`, `label_ref` and
`labelled_at`. Run `python modules/deadlines/replay.py --lead-time
<reviewed-lead-time.json>`. Report detected and before-hearing counts plus
median first-detection lead time. Use production delivery receipts for actual
notification timing. The existing verification and timeline tests exercise
scoring and consent logic without claiming any historical performance.
