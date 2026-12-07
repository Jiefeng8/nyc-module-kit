# deadlines

Team **Deadlines & Licences** (branch `food-carts`).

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
| `test_deadlines.py` | Tests for `verify_summons`, `playbooks`, `packets`, and `service` | Track B |
| `fixtures/oath_sample.json` | Sample OATH rows and labelled test cases (no real names) | Track B |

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

## Key rules to remember

1. **All code stays in `modules/deadlines/`.** The repo bot blocks PRs that edit files outside this folder.
2. **Dates come from plain Python, never an LLM.** Missing or bad dates return `UNKNOWN`.
3. **Never submit forms or pay anything.** Filings are hand-off links for the user.
4. **Drop personal names and photos.** Never store `respondent_last_name` or raw photos.
5. **Keep top-level imports standard-library + `foundation/` only** so GitHub CI passes without installing packages.
