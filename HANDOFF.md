# tender-audit Handoff

## 1. Architecture & Key Decisions
- **Modular `checks_*` Architecture**: `src/tender_audit/checks.py` is a thin orchestrator + backward-compatible facade over 5 acyclic submodules:
  - `checks_common.py`: shared regexes, `_RUN_CACHE`, `_fmt_rate`, `_parse_num`, `_extract_udin`, `_firm_name_matches`.
  - `checks_bidder_docs.py`: UVAM directory, multi-stage QR decoder (`zxingcpp` + OpenCV 250 DPI/Otsu/adaptive/corners + `decoder_v: 2` cache), Udyam-over-NSIC precedence, Financial Tabulation + Math Check.
  - `checks_ireps.py`: NIT clause baseline diff, Payment Terms, F.O.R., Warranty, Delivery Schedule, PVC.
  - `checks_eoffice.py`: eOffice Notings/Quantity Review, Zonal POs, Rate Justification, Capacity/Quality Audit.
  - `checks_tcm.py`: TCM accuracy, Folio Linkages, Section 6.2 PVC Updation Math (with live IREPS PO PDF cross-check), Section 6.3 Split-Ratio Math, Section 8.0 Draft PO checks.
- **Direct IREPS PO Downloader (`ireps_po.py`)**: Stdlib-only downloader (`https://www.ireps.gov.in/ireps/etender/pdfdocs/MMIS/PO/{YYYY}/{RLY_CODE}/{PO_NO}.pdf`) with empirically verified zone codes (`NER=04`, `SR=06`, `SCR=07`), atomic `.pdf` + `.meta.json` caching, and `parse_po_pdf_text` / `parse_po_pdf_rates`.
- **Structured Output**: `build_verified_facts` writes `VERIFIED_FACTS.md`, `VERIFIED_FACTS.html`, and `verified_facts.json` (consumed by `draft_tcm.py`).

## 2. Key Files Created / Modified
- `src/tender_audit/checks_common.py`, `checks_bidder_docs.py`, `checks_ireps.py`, `checks_eoffice.py`, `checks_tcm.py`, `checks.py`
- `src/tender_audit/ireps_po.py`
- `src/tender_audit/parser.py`, `cdp.py`, `auditor.py`, `cli.py`, `draft_tcm.py`
- `tests/test_checks.py`, `tests/test_ireps_po.py`

## 3. Working vs. Pending
- **Working**: All 16 `unittest` tests pass; `tender-audit check` and `draft-tcm` run cleanly on `03267025` and `11261008B`.
- **Pending**: None.

## 4. Exact Next Step
Run `.venv/bin/python -m unittest discover -s tests -v` or `.venv/bin/tender-audit check ~/tenders/<TENDER_ID>` for any new tender.
