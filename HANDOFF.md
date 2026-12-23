# tender-audit Handoff

## 1. Architecture & Key Decisions
- **Modular `checks_*` Architecture**: `src/tender_audit/checks.py` is a thin orchestrator + backward-compatible facade over 5 acyclic submodules (`checks_common.py`, `checks_bidder_docs.py`, `checks_ireps.py`, `checks_eoffice.py`, `checks_tcm.py`).
- **Bid-Rigging & Sister-Concern Checks**: `_check_bid_rigging` (`checks_eoffice.py`) checks DSC/IP/contact/street fields across `ireps_tech_tabulation.md` and `bidder_offers/*_offer.md`, corroborating against bidder docs/PDFs and downgrading uncorroborated `/24` subnet overlaps to `INFO`. `_check_allied_sister_concerns` (`checks_ireps.py`) cross-checks PAN/GSTIN root, IP, email, phone, PO address, and UVAM sister-concern declarations.
- **Deduplicated Extraction & CDP Download Hardening**: `_common_docs` deduplicates shared tender PDFs (`dd3fd9c`), and `cdp.py` includes retry loops, modal dismissal, and extended Notings (`300_000 ms`) / Correspondence (`900_000 ms`) timeouts (`d956673`).
- **LAN Distribution Layout**: `lan_server/` has `modules/` (`darwin-arm64/`, `linux-x86_64/`, `win32-AMD64/`), `public/`, `runtime/`, and `wheels/` subdirectories (currently empty).

## 2. Key Files Created / Modified
- `src/tender_audit/checks_common.py`, `checks_bidder_docs.py`, `checks_ireps.py`, `checks_eoffice.py`, `checks_tcm.py`, `checks.py`
- `src/tender_audit/ireps_po.py`, `parser.py`, `cdp.py`, `auditor.py`, `cli.py`, `draft_tcm.py`
- `tests/test_checks.py`, `tests/test_ireps_po.py`, `tests/test_ireps_parser.py`

## 3. Working vs. Pending
- **Working**: `uv run pytest -q` passes **102 tests** (including `ParsedIreps` HTML-first parser, group bid carry-forward, `_OCR_DONE_MARKER`, `alt_cache_dirs` reuse, `on_progress`, `elig_res` pass-through, `_extract_pdf_cached` mtime/error/atomic-write hardening, local-content helpers, `_bidder_doc_corpus` fallback, QR page-priority/legacy-cache re-decode, and scoped `_common_docs` refresh); `uv run ruff check src scripts tests` passes with 0 errors.
- **Facade & cache hardening (Phase 5c–5d)**: Restored all 6 missing `checks_bidder_docs` re-exports in `checks.py` with `__all__`, fixed 5 `E402` notices, passed `docs_map` into `_check_supplier_class_and_local_content`, wired `alt_cache_dirs`/`on_progress` at all `_extract_pdf_cached` call sites in `checks_bidder_docs.py` (incl. L1313 fallback & L1483 inspection), hardened `_extract_pdf_cached` (mtime invalidation, per-page OCR error handling, atomic writes), extracted `_extract_lc_doc_fields` / `_parse_lc_cert_date`, added `_extracted_bidder` fallback to `_bidder_doc_corpus`, and fixed case-insensitive Udyam cache scans in `checks_tcm.py`.
- **Smoke harness**: `scripts/smoke_tenders.py` supports `-q/--quiet`, per-step elapsed timings, and `--record --tender` merging into `.bridge/tender_smoke_baseline.json`. Post-5d live `--check` passed on all 5 baseline tenders (`03267016`, `03267024`, `03267025`, `11261008B`, `16265019`).
- **Phase 5e**: Updated `_decode_pdf_qr_url` (`checks_bidder_docs.py`) to prioritize UDYAM/MSME/NSIC pages up to 50 pages before slicing `max_pages=6`, prefer official Udyam verification URLs, and ignore plain-text GST QRs; updated `_verify_udyam_qr_cached` to re-decode legacy non-URL `non_official` entries; scoped `_extract_folder_impl` (`parser.py`) via `only_files`/`common_refreshed` so `_common_docs` reuse skips unrelated OCR-heavy PDFs and summary overwrites.
- **Phase 5f (Code Review & Cleanup)**: Narrowed broad exception handlers with logging (`auditor.py`, `cdp.py`, `ireps_po.py`, `cli.py`, `checks_bidder_docs.py`), bounded `sr_auto_perf` regex backtracking (`checks_ireps.py`), extracted shared `_load_zonal_pos_cache`/`_scan_zonal_pos_pvc`/`_bidder_cache_dirs` helpers (`checks_common.py`), scoped `scripts/smoke_tenders.py` BidId extraction to bracketed IDs + `| L<n> |` rows and re-recorded baseline, and resolved all `ruff --select UP` notices.
- **Recorded Baselines**: 6 tenders match `.bridge/tender_smoke_baseline.json` (`03267016`, `03267017`, `03267024`, `03267025`, `11261008B`, `16265019`; `fail=0`).
- **Pending**: Populating `lan_server/` if bundling for offline/LAN deployment; optional follow-ups include checking `_common_docs/SR_Tender_Condition.pdf` version drift and SHA-256 content-hash dedup in `_extract_pdf_cached`.

## 4. Exact Next Step
Run `uv run pytest -q` and `uv run python scripts/smoke_tenders.py -q --check --tender <TENDER_ID>` (or `uv run tender-audit check ~/tenders/<TENDER_ID>` for any new tender).
