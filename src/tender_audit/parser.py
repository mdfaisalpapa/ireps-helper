"""PDF and OCR extraction pipeline producing Markdown with page markers."""

from __future__ import annotations

import concurrent.futures
import os
import re
from datetime import datetime
from pathlib import Path

import pymupdf
import pymupdf4llm
import pytesseract
from PIL import Image

MIN_TEXT_CHARS = 50
OCR_DPI = 200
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


def _strip_ireps_sig(text: str) -> str:
    """Strip IREPS digital signature boilerplate before checking text length."""
    return _IREPS_SIG_RE.sub("", text or "").strip()


def _extract_page_markdown(doc: pymupdf.Document, page_index: int) -> tuple[str, bool]:
    """Extract Markdown for a single 0-indexed page, falling back to plain text and OCR."""
    text = ""
    used_ocr = False
    try:
        text = pymupdf4llm.to_markdown(doc, pages=[page_index]) or ""
    except Exception:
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


def extract_folder(folder_path: str | Path, force: bool = False) -> list[Path]:
    """Extract all PDFs in folder_path to _extracted/<filename>.md with <!-- Page N --> markers."""
    root = Path(folder_path).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Folder not found: {root}")

    extracted_dir = root / "_extracted"
    extracted_dir.mkdir(parents=True, exist_ok=True)

    pdf_files = sorted(
        (
            p
            for p in root.iterdir()
            if p.is_file() and p.suffix.lower() == ".pdf" and p.name not in IGNORED_BOILERPLATE_PDFS
        ),
        key=lambda p: p.name.lower(),
    )

    outputs: list[Path] = []
    total = len(pdf_files)
    for i, pdf_path in enumerate(pdf_files, 1):
        out_path = extracted_dir / f"{pdf_path.stem}.md"
        if not force and out_path.is_file() and out_path.stat().st_mtime >= pdf_path.stat().st_mtime:
            outputs.append(out_path)
            continue

        ts = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts}] [extract {i}/{total}] Processing {pdf_path.name}...", flush=True)
        doc = pymupdf.open(pdf_path)
        ocr_pages = 0
        try:
            sections: list[str] = [""] * len(doc)
            ocr_tasks: list[tuple[int, Image.Image]] = []
            for idx in range(len(doc)):
                text = ""
                try:
                    text = pymupdf4llm.to_markdown(doc, pages=[idx]) or ""
                except Exception:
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

                workers = min(4, os.cpu_count() or 2)
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    for p_idx, ocr_txt in pool.map(_run_ocr, ocr_tasks):
                        if ocr_txt:
                            ocr_pages += 1
                        sections[p_idx] = f"<!-- Page {p_idx + 1} -->\n{ocr_txt}"
        finally:
            doc.close()

        out_path.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
        ts_done = datetime.now().strftime("%H:%M:%S")
        print(f"[{ts_done}] [parser] {pdf_path.name}: {len(sections)} page(s), {ocr_pages} OCR page(s)", flush=True)
        outputs.append(out_path)

    return outputs
