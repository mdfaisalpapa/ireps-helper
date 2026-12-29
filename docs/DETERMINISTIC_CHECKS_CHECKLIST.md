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

- [ ] **MSE 25% Share & Sub-Target Compliance** (`03255650-WCMS`, `03267016`)
  - Verify eligible MSE bidders within `L1 + 15%` received 25% of NPQ (and 4% SC/ST, 3% Women sub-targets where eligible bidders exist).
- [ ] **Post-Opening Clarification Response Tracking** (`03267016`, `03255650`, `11261008B`)
  - Track every `"clarification sought"` / `"asked to submit"` folio (`F/xxx`) and verify a reply folio is cited before the decision date.
- [ ] **TC Version / Re-Evaluation / Addendum Diff** (`03255611-clarification`, `03267004 after nego`, `ERC V Corrected`)
  - Flag `Under Clarification`, `Corrected`, `Supplementary`, or `2nd Nego` tenders and highlight changes vs. prior finalized versions.
- [ ] **Negotiation & 2nd-Round Savings Arithmetic** (`11251008A - 2nd Nego`, `03267004 after nego`, `26255020 - 2nd nego`)
  - Verify `(Original Rate − Revised Rate) × Qty == Stated Saving` and `((Orig − Rev) / Orig) × 100 == Stated % Reduction`.
- [ ] **Jurisdiction, Force Majeure, LD & Anti-Profiteering (ITC) Clauses** (`03255650`, `26255032A`)
  - Assert Section 8.0 retains Madras High Court / Chennai jurisdiction (SR), LD clause, Force Majeure, and GST anti-profiteering / ITC pass-through clause.
- [ ] **Security Deposit (SD) Calculation & Cap Check** (`03255650`, `03267017`)
  - Verify stated SD `%` and rupee value against PO Purchase Value and applicable ceiling; flag waivers lacking Finance concurrence.
- [ ] **Staggered Delivery / Inventory Accumulation Check** (`04260989`)
  - Verify staggered delivery slots sum to total qty and match DP end-dates.
- [ ] **Quantity Tolerance (`±5%` / `±30%`) Consistency** (`03267016`, `03267024`)
  - Verify NIT Option Clause (`30%`) and tolerance match Section 8.0 without bidder deviation.
- [ ] **PVC Formula / Base-Rate / Circular Drift Check** (`11250455A`)
  - Compare TCM PVC formula parameters (base commodity rate, circular date, purity/grade, weights) verbatim against NIT + Corrigendum.
- [ ] **PVC Beyond-Original-DP / LD+DC Eligibility Flag** (`PVC Issue.pdf` — RB `87/RS(G)/779/9`)
  - Flag historical POs/claims citing `beyond original DP` + `LD & DC` extension for review against RB Circular `87/RS(G)/779/9`.
- [ ] **Optional Spares / Consumables Upper-Limit Cap & 5% Warranty BG** (`16265019`, `16255014A`)
  - Verify Section 8.0 cites `5% Warranty Bank Guarantee`, `Proving Test Certificate (Annexure L)`, and caps/excludes optional spares from base machine cost.
- [ ] **M&P Evaluation — Basic Machine vs. Optional Spares / Accessories Ratio** (`16265019`)
  - Flag abnormally high `Optional Spares` or `Concomitant Accessories` ratios relative to Basic Machine cost.

---

## Wave 3 — Profile-Gated Checks

- [ ] **All-Bidder DIN & Partnership-Deed Spouse/Partner Pass** (`03267016`)
  - Lightweight index pass for 8-digit DIN and exact partnership-deed spouse/partner overlaps across all bidders (beyond IP/DSC-flagged pairs).
- [ ] **Minimum Wages / Statutory EPF-ESI Compliance** (`CWTCBRENCOFTYPE2527`, `ELW-ACL-E70-29-2026`)
  - Verify bidder rate breakup covers statutory minimum wage + PF/ESI floor when NIT invokes Minimum Wages.
- [ ] **Refurbishing / Rejected-Item Rate Split** (`CWRFCTRBTIMKEN2026`)
  - Verify separate quoted/negotiated rates for Serviceable/Refurbished vs. Rejected items and credit/buy-back values.
- [ ] **Average Annual Contractual Turnover (`V/N` or `V`) & Completion Period Check** (`ELW-ACL-E70-29-2026`)
  - Parse financial-capacity formula and flag completion-period mismatches vs. referenced prior contracts.
- [ ] **EPC Bid Capacity (`Annex-IIIB`) & JV Share Arithmetic** (`09-CE-CN-ERS-2025-EPC`)
  - Extend NIT-gated Bid Capacity check to EPC `Annex-IIIB` and JV partner weighting (`lead >= 51%`).
- [ ] **EPC Financial Capacity: `15% Net Worth` & `Similar Work` Threshold** (`09-CE-CN-ERS-2025-EPC`)
  - Verify audited Net Worth / CA-certified UDIN figures against NIT thresholds.
- [ ] **Plan Head / Fund Allocation & Competency (DoP) Verification** (`09-CE-CN-ERS-2025-EPC`, `16265019`)
  - Compare tender value against Delegation of Powers / acceptance authority and verify Plan Head / Detailed Estimate / Finance concurrence noting.

---

## Pending OCR Note

- `Technical Minutes/Compliance-of-TDS-25.02.2026.pdf` is image-only (2 chars native text) and has not yet been mined for TDS-specific checks (`194C`/`194Q`, `206AA`/`206AB`, GST TDS).
