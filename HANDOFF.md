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
- **Working**: All 54 `unittest` tests pass (`Ran 54 tests in 1.370s — OK`), including corroboration, uncorroborated `/24` `INFO` downgrade, and `/24` subnet corroborated by shared doc email.
- **Pending**: Populating `lan_server/` distribution artifacts if bundling for offline/LAN deployment.

## 4. Exact Next Step
Run `.venv/bin/python -m unittest discover -s tests -v` or `.venv/bin/tender-audit check ~/tenders/<TENDER_ID>` for any new tender.
