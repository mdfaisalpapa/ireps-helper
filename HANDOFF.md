# tender-audit Handoff

## 1. Architecture & Key Decisions
- **Modular `checks_*` Architecture**: `src/tender_audit/checks.py` is a thin orchestrator + backward-compatible facade over 5 acyclic submodules (`checks_common.py`, `checks_bidder_docs.py`, `checks_ireps.py`, `checks_eoffice.py`, `checks_tcm.py`).
- **Bid-Rigging & Sister-Concern Checks**: `_check_bid_rigging` (`checks_eoffice.py`) checks DSC/IP/contact/street fields across `ireps_tech_tabulation.md` and `bidder_offers/*_offer.md`, corroborating against bidder docs/PDFs and downgrading uncorroborated `/24` subnet overlaps to `INFO`. `_check_allied_sister_concerns` (`checks_ireps.py`) cross-checks PAN/GSTIN root, IP, email, phone, PO address, and UVAM sister-concern declarations.
- **Deduplicated Extraction & CDP Download Hardening**: `_common_docs` deduplicates shared tender PDFs (`dd3fd9c`), and `cdp.py` includes retry loops, modal dismissal, and extended Notings (`300_000 ms`) / Correspondence (`900_000 ms`) timeouts (`d956673`).
- **LAN Distribution Layout**: `lan_server/` has `modules/` (`darwin-arm64/`, `linux-x86_64/`, `win32-AMD64/`), `public/`, `runtime/`, and `wheels/` subdirectories (currently empty).

## 2. Key Files Created / Modified
- `src/tender_audit/checks_common.py`, `checks_bidder_docs.py`, `checks_ireps.py`, `checks_eoffice.py`, `checks_tcm.py`, `checks.py`
- `src/tender_audit/ireps_po.py`, `parser.py`, `cdp.py`, `auditor.py`, `cli.py`, `draft_tcm.py`
- `tests/test_checks.py`, `tests/test_ireps_po.py`

## 3. Working vs. Pending
- **Working**: `uv run pytest -q` passes **94 tests** (including `ParsedIreps` HTML-first parser, group bid carry-forward, `_OCR_DONE_MARKER`, `alt_cache_dirs` reuse, `on_progress`, and `elig_res` pass-through); `uv run ruff check --select F821,F841,E9 src scripts tests` passes with 0 errors.
- **Smoke harness**: `scripts/smoke_tenders.py` supports `-q/--quiet`, per-step elapsed timings, and `--record --tender` merging into `.bridge/tender_smoke_baseline.json`. All 5 baseline tenders (`03267016`, `03267024`, `03267025`, `11261008B`, `16265019`) match baseline.
- **Pending**: Caching/recording `~/tenders/03267017/`, deduplicating the local-content block in `checks_bidder_docs.py`, cleaning remaining `ruff` warnings (193 `F401`, 10 non-`F401`), and populating `lan_server/` if bundling for offline/LAN deployment.

## 4. Exact Next Step
Run `uv run pytest -q` and `uv run python scripts/smoke_tenders.py -q --check --tender <TENDER_ID>` (or `uv run tender-audit check ~/tenders/<TENDER_ID>` for any new tender).
