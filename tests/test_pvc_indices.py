"""Unit tests for offline-cached WPI / CPI-IW PVC index store and cross-checks."""

from __future__ import annotations

from pathlib import Path

from tender_audit import pvc_indices


def test_parse_month_and_canonical_key() -> None:
    assert pvc_indices.parse_month_label("Aug-26") == "2026-08"
    assert pvc_indices.parse_month_label("INDX_07_2026") == "2026-07"
    assert pvc_indices.parse_month_label("2026-08") == "2026-08"
    assert pvc_indices.canonical_index_key("Manufacture of Plastic products") == "plastics"
    assert pvc_indices.canonical_index_key("Fuel and Power") == "fuel_power"
    assert pvc_indices.canonical_index_key("Average monthly consumer price index for industrial workers") == "cpi_iw"


def test_import_wpi_and_cpi_csv_and_verify_tcm(tmp_path: Path) -> None:
    common = tmp_path / "_common_docs"
    common.mkdir()
    wpi_csv = tmp_path / "wpi_2022.csv"
    wpi_csv.write_text(
        "comm_name,Jul-26,Aug-26\n"
        "Manufacture of Plastics Products,105.6,106.1\n"
        "Fuel & Power,105.2,108.5\n",
        encoding="utf-8",
    )
    cpi_csv = tmp_path / "cpi_iw.csv"
    cpi_csv.write_text(
        "month,year,index_value\n"
        "Jul,2026,153.2\n"
        "Aug,2026,154.4\n",
        encoding="utf-8",
    )
    r_w = pvc_indices.import_wpi_csv(wpi_csv, common, series="2022-23")
    r_c = pvc_indices.import_cpi_iw_csv(cpi_csv, common)
    assert r_w["points"] == 4
    assert r_c["points"] == 2

    tdir = tmp_path / "03267016"
    tdir.mkdir()
    tc_ok = (
        "PVC formula with 2022-23 series\n"
        "C1 (Manufacture of Plastic products)(F/4183)\tAug-26\t106.1\n"
        "C0 (Manufacture of Plastic products)(F/4183)\tJul-26\t105.6\n"
        "L1 (Average monthly consumer price index for industrial workers)\tAug-26(F/4185)\t154.4\n"
        "L0 (Average monthly consumer price index for industrial workers)\tJul-26(F/4185)\t153.2\n"
        "F1 (Fuel and Power)(F/4186)\tAug-26\t108.5\n"
        "F0 (Fuel and Power)(F/4186)\tJul-26\t105.2\n"
    )
    checked, mm = pvc_indices.verify_tcm_indices_against_cache(tc_ok, tdir)
    assert checked == 6 and mm == []

    tc_bad = tc_ok.replace("108.5", "112.0")
    checked2, mm2 = pvc_indices.verify_tcm_indices_against_cache(tc_bad, tdir)
    assert checked2 == 6 and len(mm2) == 1
    assert "fuel_power" in mm2[0] and "112.0" in mm2[0] and "108.5" in mm2[0]


def test_extract_po_pvc_terms_and_tcm_crosscheck() -> None:
    from tender_audit.ireps_po import extract_po_pvc_terms

    spaced_po = (
        "PVC :APPLICABLE, Safety : YES\n"
        "The PVC formula applicable for the item "
        "P 1 = [(P 0 /100)x{20 +(46 x C 1 /C0) + (14 x I 1 /I 0) + (10 x L 1 /L0 ) + (10 x F 1 /F 0)}]\n"
        "as per series 2011-12. prevalent during the month just preceding the month of call."
    )
    t1 = extract_po_pvc_terms(spaced_po)
    assert t1["pvc_applicable"] is True
    assert t1["fixed_weight"] == 20.0
    assert t1["variable_weights"] == [46.0, 14.0, 10.0, 10.0]
    assert t1["base_year"] == "2011-12"
    assert t1["lag_months"] == 1

    annex_po = "PVC :APPLICABLE. Price Variation Clause is applicable as per PVC annexure attached to this tender."
    t2 = extract_po_pvc_terms(annex_po)
    assert t2["pvc_applicable"] is True
    assert t2["formula_in_annexure"] is True
    assert t2["variable_weights"] == []

    no_pvc_po = "PVC :NOT APPLICABLE, Safety : NO"
    t3 = extract_po_pvc_terms(no_pvc_po)
    assert t3["pvc_applicable"] is False
