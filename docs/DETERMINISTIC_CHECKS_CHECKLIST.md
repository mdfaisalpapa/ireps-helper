# Deterministic Checks Checklist

Derived from mining **30 representative Tender Committee Minutes** in `/home/facaoswper/Box/Others/Office Stuff/SWPER/Tenders/` (`Final Minutes/`, `Nego TCM/`, and `Technical Minutes/`), covering Track Fittings/RC, Turnouts/WCMS, Rolling Stock, Electrical/S&T, M&P/CAMC, Service/Refurbishing/PAC, 2nd-Round Negotiations, Works/EPC, and PVC Policy.

---

## Already Implemented (Commit `17f98cb`)

- [x] MSE 3-Year Upward Classification Retention (`S.O. 4926(E)` dt. 18.10.2022)
- [x] Bidirectional MSE Ownership Check (IREPS vs. Udyam PDF/QR `Gender` & `Social Category`)
- [x] NPQ Deduction Math (`Gross/Revised Req − Option Clause Qty == NPQ`) & RC Validity Date Consistency
- [x] Mandatory LCC-at-Supply Clause in Section 8.0 (`> Rs. 10 Cr` tenders, `Clause 16.1(c)`)
- [x] PVC Base-Month Lag (`1 Month Prior to TOD`) & Discharge / Unreasonableness Alert (`> 25%` higher)
- [x] NIT-Gated Bid Capacity Arithmetic Check (ERC clips / clause-gated only; `X*1.25 - Y`)
- [x] Post-Opening Banning / Debarment / Delisting Alert (with Rule 151(iii) / MII boilerplate exclusions)
- [x] Director `DIN` Overlap in `_corroborate_flagged_bidder_docs()`

---

## Wave 1 — Quick, High-ROI Checks Across `~/tenders`

- [x] **CAMC 5-Year NPV Discounting Arithmetic** (`16265019`, `16255014A`)
  - Verify `NPV = Σ(Year_t × (1 + GST) / (1 + r)^t)` (typically `r = 10%`, `t = warranty+1..warranty+amc`) and reconcile `Basic Machine + Concomitant + Turnkey + PM + CAMC_NPV` against `All Inclusive Value (Group)` in `ireps_fin_tabulation` and TCM Section 6.
- [x] **Multi-Line Group Total Verification in TCM Section 8.0** (`16265019`)
  - Parse all line items (`Basic Machine`, `Concomitant Accessories`, `Turnkey/Foundation`, `Preventive Maintenance`, `CAMC`, `Optional Spares`, `Consumables`) per vendor block and reconcile their sum (+ GST/freight/packing) against `Purchase Value`.
- [x] **Offer Validity vs. TC / Latest Noting Date** (All tenders)
  - Extract offer validity expiry (`TOD + validity_days`) and compare against TCM date / latest noting date; flag expired or `< 15 days` remaining validity.
- [x] **Freight Reasonableness / Outlier Check** (All tenders)
  - When bidders quote separate `Freight` charges (`> 0`), compare `Freight / unit` across bidders and flag outliers (`> 2×` peer median).
- [x] **Drawing / Specification Alteration (`Alt-N` / Rev) Exact Match** (`03255650-WCMS`, `03255652`, `03267016`, `03267017`, `03267024`, `03267025`)
  - Compare `Drg No.` / `Alt-X` / `IRS-T-XX-YYYY` across NIT, Corrigendum, and TCM; flag mismatched or stale alteration/year references.

---

## Wave 2 — Policy & Governance

- [x] **MSE 25% Share & Sub-Target Compliance** (`03255650-WCMS`, `03267016`)
  - Verify eligible MSE bidders within `L1 + 15%` received 25% of NPQ (and 4% SC/ST, 3% Women sub-targets where eligible bidders exist).
- [x] **Post-Opening Clarification Response Tracking** (`03267016`, `03255650`, `11261008B`)
  - Track every `"clarification sought"` / `"asked to submit"` folio (`F/xxx`) and verify a reply folio is cited before the decision date.
- [x] **TC Version / Re-Evaluation / Addendum Diff** (`03255611-clarification`, `03267004 after nego`, `ERC V Corrected`)
  - Flag `Under Clarification`, `Corrected`, `Supplementary`, or `2nd Nego` tenders and highlight changes vs. prior finalized versions.
- [x] **Negotiation & 2nd-Round Savings Arithmetic** (`11251008A - 2nd Nego`, `03267004 after nego`, `26255020 - 2nd nego`)
  - Verify `(Original Rate − Revised Rate) × Qty == Stated Saving` and `((Orig − Rev) / Orig) × 100 == Stated % Reduction`.
- [x] **Jurisdiction, Force Majeure, LD & Anti-Profiteering (ITC) Clauses** (`03255650`, `26255032A`)
  - Assert Section 8.0 retains Madras High Court / Chennai jurisdiction (SR), LD clause, and GST anti-profiteering / ITC pass-through clause. (Force Majeure intentionally skipped — lives in referenced IRS Conditions, not pasted verbatim in Section 8.0.)
- [x] **Security Deposit (SD) Calculation & Cap Check** (`03255650`, `03267017`)
  - Flag Section 8.0 SD waivers despite poor performance / 50% restriction; extended with governance assertions.
- [x] **Staggered Delivery / Inventory Accumulation Check** (`04260989`)
  - Verify staggered delivery slot percentages sum to 100%.
- [x] **Quantity Tolerance (`±5%` / `±30%`) Consistency** (`03267016`, `03267024`)
  - Verify NIT Option Clause (`30%`) is cited in Section 8.0.
- [x] **PVC Formula / Base-Rate / Circular Drift Check** (`11250455A`)
  - Compare base commodity rates (`Rs. X per MT/kg`) across NIT and TCM.
- [x] **PVC Beyond-Original-DP / LD+DC Eligibility Flag** (`PVC Issue.pdf` — RB `87/RS(G)/779/9`)
  - Flag historical POs/claims citing `beyond original DP` + `LD & DC` extension for review against RB Circular `87/RS(G)/779/9`.
- [x] **Optional Spares / Consumables Upper-Limit Cap & 5% Warranty BG** (`16265019`, `16255014A`)
  - Verify Section 8.0 cites `5% Warranty Bank Guarantee` and `Proving Test Certificate (Annexure L)` for M&P/CAMC tenders.
- [x] **M&P Evaluation — Basic Machine vs. Optional Spares / Accessories Ratio** (`16265019`)
  - Flag when Optional Spares / Consumables exceed Group Total or `> 25%` of Draft PO Purchase Value.

---

## Wave 3 — Profile-Gated Checks

- [x] **All-Bidder DIN & Partnership-Deed Spouse/Partner Pass** (`03267016`)
  - Lightweight index pass for 8-digit DIN overlaps across all bidders (beyond IP/DSC-flagged pairs).
- [x] **Minimum Wages / Statutory EPF-ESI Compliance** (`CWTCBRENCOFTYPE2527`, `ELW-ACL-E70-29-2026`)
  - Gated check when NIT invokes Minimum Wages + EPF/ESI.
- [x] **Refurbishing / Rejected-Item Rate Split** (`CWRFCTRBTIMKEN2026`)
  - Gated check for separate Serviceable/Refurbished vs. Rejected rates and credit/buy-back values.
- [x] **Average Annual Contractual Turnover (`V/N` or `V`) & Completion Period Check** (`ELW-ACL-E70-29-2026`)
  - Gated check for `V/N` formula and completion-period mismatches vs. referenced prior contracts.
- [x] **EPC Bid Capacity (`Annex-IIIB`) & JV Share Arithmetic** (`09-CE-CN-ERS-2025-EPC`)
  - Gated check for Annex-IIIB formula and JV partner share sum (`100%`, lead `>= 51%`).
- [x] **EPC Financial Capacity: `15% Net Worth` & `Similar Work` Threshold** (`09-CE-CN-ERS-2025-EPC`)
  - Gated check surfacing audited UDIN Net Worth threshold verification.
- [x] **Plan Head / Fund Allocation & Competency (DoP) Verification** (`09-CE-CN-ERS-2025-EPC`, `16265019`)
  - Extracts Plan Head, Detailed Estimate / Law Book, and Acceptance/DoP authority references.

---

## Pending OCR Note

- The following files in Box have `< 50` chars native text (image-only / rasterized PDFs):
  - `Technical Minutes/Compliance-of-TDS-25.02.2026.pdf` (3p, 2 chars)
  - `Final Minutes/11255003ABC.pdf` (26p, 25 chars)
  - `Final Minutes/11255003ABC-Supp1.pdf` (10p, 9 chars)
  - `Final Minutes/26255010 2 x 130 KVA Static Convertor-SIV.pdf` (14p, 13 chars)
  - `Final Minutes/44250247.pdf` (47p, 46 chars)
  - `Final Minutes/44250247 YOKE FOR UPGRADED HIGH TENSILE CBC.pdf` (47p, 46 chars)
  - `Final Minutes/44255009-CASNUB Bogie BOXNHL Wagon- 2nd Nego Final.pdf` (22p, 21 chars)
  - `Nego TCM/03255611.pdf` (11p, 10 chars)
  - `Nego TCM/26255010.pdf` (21p, 20 chars)

## Wave 4 — Full 101-PDF Corpus Additions

- [x] **5%/10% Warranty Bank Guarantee Tolerance** (`16255014A`, `16265006`, `26255014` vs `16265019`)
- [x] **STQC / Cyber-Security Certification Check** (`82255579-SCADA`, `04255005`, `21255004A`, `26255029` VSS)
- [x] **Offer Withdrawal / Counter-Offer Decline & EMD Forfeiture Alert** (`03267017`)
- [x] **Reliability / Field-Failure History Alert** (`26255014-IGBT`, `26255020 Main Compressor`)
- [x] **Bidder Representation / Vigilance Letter Tracking** (`03267006-CGRSP`)
- [x] **Railway Standard Fall Clause Consistency (NIT vs. TCM)** (`03255601A`, `11250455A`)
- [x] **Partial Retender Balance Quantity Reconciliation** (`03267004 MKV ERC`)
