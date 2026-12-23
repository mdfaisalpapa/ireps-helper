"""PDF and OCR extraction pipeline producing Markdown with page markers."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
from datetime import datetime
from collections.abc import Callable
from pathlib import Path

import pymupdf
import pymupdf4llm
import pytesseract
from PIL import Image

from tender_audit.logging_utils import attach_tender_log, get_logger

logger = get_logger(__name__)

MIN_TEXT_CHARS = 50
OCR_DPI = 200
SUMMARY_FILENAME = "_extraction_summary.json"
IGNORED_BOILERPLATE_PDFS = {
    "AboutUs.pdf",
    "Copyright.pdf",
    "Disclamier_en.pdf",
    "PrivacyPolicy.pdf",
    "TermsAndCondition.pdf",
    "eoffice_complete_file.pdf",  # Indexed selectively by folio range in checks.py
    "eoffice_correspondence.pdf",
}

_IREPS_SIG_RE = re.compile(
    r"(?:page\s+\d+\s+of\s+\d+|Digitally\s+signed\s+by\b.*?Signature\s+Not\s+Verified|Reason\s*:\s*IREPS-CRIS|Location\s*:\s*New\s+Delhi)",
    re.I | re.S,
)


def _find_common_docs_dir(folder_root: Path) -> Path | None:
    for candidate in (folder_root.parent / "_common_docs", Path("~/tenders/_common_docs").expanduser()):
        try:
            if candidate.is_dir() and (candidate / "manifest.json").is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def _resolve_common_canonical_pdf(pdf_path: Path, common_dir: Path) -> Path | None:
    manifest_path = common_dir / "manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read common manifest %s: %s", manifest_path, exc)
        return None
    entries = data.get("common_attachments", [])
    stem_norm = re.sub(r"[\s_-]+", " ", pdf_path.stem).strip().lower()
    name_lower = pdf_path.name.lower()
    for entry in entries:
        cfile = (entry.get("canonical_file") or "").strip()
        if not cfile:
            continue
        cpath = common_dir / cfile
        if not cpath.is_file():
            continue
        if name_lower == cfile.lower() or pdf_path.stem.lower() == Path(cfile).stem.lower():
            return cpath
        for pat in entry.get("match_patterns", []):
            try:
                if re.search(pat, stem_norm, re.IGNORECASE) or re.search(pat, pdf_path.stem.replace("_", " "), re.IGNORECASE):
                    return cpath
            except re.error:
                continue
    return None


def _strip_ireps_sig(text: str) -> str:
    """Strip IREPS digital signature boilerplate before checking text length."""
    return _IREPS_SIG_RE.sub("", text or "").strip()


def _extract_page_markdown(doc: pymupdf.Document, page_index: int) -> tuple[str, bool]:
    """Extract Markdown for a single 0-indexed page, falling back to plain text and OCR."""
    text = ""
    used_ocr = False
    try:
        text = pymupdf4llm.to_markdown(doc, pages=[page_index]) or ""
    except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("pymupdf4llm failed on page %d: %s", page_index + 1, exc)
        text = ""

    if len(_strip_ireps_sig(text)) < MIN_TEXT_CHARS:
        page = doc[page_index]
        plain = page.get_text("text") or ""
        if len(_strip_ireps_sig(plain)) >= len(_strip_ireps_sig(text)):
            text = plain

    if len(_strip_ireps_sig(text)) < MIN_TEXT_CHARS:
        page = doc[page_index]
        pix = page.get_pixmap(dpi=OCR_DPI)
        mode = "RGBA" if pix.alpha else "RGB"
        img = Image.frombytes(mode, [pix.width, pix.height], pix.samples)
        ocr_text = pytesseract.image_to_string(img) or ""
        if ocr_text.strip():
            text = ocr_text
            used_ocr = True

    return text.strip(), used_ocr


def extract_folder(
    folder_path: str | Path,
    force: bool = False,
    on_progress: Callable[[str], None] | None = None,
) -> list[Path]:
    """Extract all PDFs in folder_path to _extracted/<filename>.md with <!-- Page N --> markers."""
    root = Path(folder_path).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Folder not found: {root}")

    with attach_tender_log(root):
        return _extract_folder_impl(root, force=force, on_progress=on_progress)


def _extract_folder_impl(
    root: Path,
    force: bool = False,
    on_progress: Callable[[str], None] | None = None,
    only_files: set[str] | None = None,
) -> list[Path]:
    extracted_dir = root / "_extracted"
    extracted_dir.mkdir(parents=True, exist_ok=True)

    all_pdfs = sorted(
        (p for p in root.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"),
        key=lambda p: p.name.lower(),
    )
    ignored_boilerplate = [p.name for p in all_pdfs if p.name in IGNORED_BOILERPLATE_PDFS]
    pdf_files = [p for p in all_pdfs if p.name not in IGNORED_BOILERPLATE_PDFS]
    if only_files is not None:
        pdf_files = [p for p in pdf_files if p.name in only_files]

    common_dir = _find_common_docs_dir(root)
    is_common_root = bool(common_dir and root == common_dir)
    common_refreshed: set[str] = set()
    outputs: list[Path] = []
    extracted_records: list[dict[str, object]] = []
    cached_files: list[str] = []
    reused_common_records: list[dict[str, str]] = []
    failed_records: list[dict[str, str]] = []
    total = len(pdf_files)
    for i, pdf_path in enumerate(pdf_files, 1):
        out_path = extracted_dir / f"{pdf_path.stem}.md"
        if not force and out_path.is_file() and out_path.stat().st_mtime >= pdf_path.stat().st_mtime:
            outputs.append(out_path)
            cached_files.append(pdf_path.name)
            continue

        if common_dir and not is_common_root:
            canonical_pdf = _resolve_common_canonical_pdf(pdf_path, common_dir)
            if canonical_pdf is not None:
                common_extracted = common_dir / "_extracted" / f"{canonical_pdf.stem}.md"
                canonical_key = canonical_pdf.name.lower()
                if (
                    (force and canonical_key not in common_refreshed)
                    or not common_extracted.is_file()
                    or common_extracted.stat().st_mtime < canonical_pdf.stat().st_mtime
                ):
                    with attach_tender_log(common_dir):
                        _extract_folder_impl(
                            common_dir,
                            force=force,
                            on_progress=on_progress,
                            only_files={canonical_pdf.name},
                        )
                    common_refreshed.add(canonical_key)
                if common_extracted.is_file():
                    content = common_extracted.read_text(encoding="utf-8")
                    header = f"<!-- Shared from _common_docs/{canonical_pdf.name} -->\n"
                    if not content.startswith("<!-- Shared from _common_docs/"):
                        content = header + content
                    out_path.write_text(content, encoding="utf-8")
                    ts_skip = datetime.now().strftime("%H:%M:%S")
                    print(f"[{ts_skip}] [extract {i}/{total}] Reused _common_docs/{canonical_pdf.name} for {pdf_path.name}", flush=True)
                    outputs.append(out_path)
                    reused_common_records.append({"file": pdf_path.name, "canonical_file": canonical_pdf.name})
                    continue

        ts = datetime.now().strftime("%H:%M:%S")
        msg = f"[extract {i}/{total}] Reading {pdf_path.name}..."
        if on_progress:
            on_progress(msg)
        print(f"[{ts}] {msg}", flush=True)
        try:
            doc = pymupdf.open(pdf_path)
        except (RuntimeError, OSError, ValueError) as exc:
            ts_err = datetime.now().strftime("%H:%M:%S")
            err_msg = f"[parser] FAILED {pdf_path.name}: {exc}"
            if on_progress:
                on_progress(err_msg)
            print(f"[{ts_err}] {err_msg}", flush=True)
            failed_records.append({"file": pdf_path.name, "error": str(exc)})
            continue
        ocr_pages = 0
        try:
            sections: list[str] = [""] * len(doc)
            ocr_tasks: list[tuple[int, Image.Image]] = []
            for idx in range(len(doc)):
                text = ""
                try:
                    text = pymupdf4llm.to_markdown(doc, pages=[idx]) or ""
                except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                    logger.warning("pymupdf4llm failed on %s page %d: %s", pdf_path.name, idx + 1, exc)
                    text = ""
                if len(_strip_ireps_sig(text)) < MIN_TEXT_CHARS:
                    plain = doc[idx].get_text("text") or ""
                    if len(_strip_ireps_sig(plain)) >= len(_strip_ireps_sig(text)):
                        text = plain
                if len(_strip_ireps_sig(text)) < MIN_TEXT_CHARS:
                    pix = doc[idx].get_pixmap(dpi=OCR_DPI)
                    mode = "RGBA" if pix.alpha else "RGB"
                    img = Image.frombytes(mode, [pix.width, pix.height], pix.samples)
                    ocr_tasks.append((idx, img))
                else:
                    sections[idx] = f"<!-- Page {idx + 1} -->\n{text.strip()}"

            if ocr_tasks:
                def _run_ocr(item: tuple[int, Image.Image]) -> tuple[int, str]:
                    p_idx, p_img = item
                    return p_idx, (pytesseract.image_to_string(p_img) or "").strip()

                os.environ.setdefault("OMP_THREAD_LIMIT", "1")
                workers = min(4, os.cpu_count() or 2)
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    for p_idx, ocr_txt in pool.map(_run_ocr, ocr_tasks):
                        if ocr_txt:
                            ocr_pages += 1
                        sections[p_idx] = f"<!-- Page {p_idx + 1} -->\n{ocr_txt}"
        except (RuntimeError, OSError, ValueError) as exc:
            ts_err = datetime.now().strftime("%H:%M:%S")
            err_msg = f"[parser] FAILED {pdf_path.name}: {exc}"
            if on_progress:
                on_progress(err_msg)
            print(f"[{ts_err}] {err_msg}", flush=True)
            failed_records.append({"file": pdf_path.name, "error": str(exc)})
            continue
        finally:
            doc.close()

        out_path.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
        ts_done = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts_done}] [parser] {pdf_path.name}: {len(sections)} page(s), {ocr_pages} OCR page(s)", flush=True)
        outputs.append(out_path)
        extracted_records.append(
            {"file": pdf_path.name, "output": out_path.name, "pages": len(sections), "ocr_pages": ocr_pages}
        )

    summary = {
        "folder": str(root),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_pdfs_found": len(all_pdfs),
        "counts": {
            "extracted": len(extracted_records),
            "cached": len(cached_files),
            "reused_common_docs": len(reused_common_records),
            "ignored_boilerplate": len(ignored_boilerplate),
            "failed": len(failed_records),
        },
        "extracted": extracted_records,
        "cached": cached_files,
        "reused_common_docs": reused_common_records,
        "ignored_boilerplate": ignored_boilerplate,
        "failed": failed_records,
    }
    if only_files is None:
        (extracted_dir / SUMMARY_FILENAME).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    return outputs
