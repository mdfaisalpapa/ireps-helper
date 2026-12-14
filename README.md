# tender-audit

Read-only tender document inspection, PDF/OCR extraction, and local audit workbench for IREPS, eOffice, and Tender Committee (TC) files.

## Setup

Requires **Python >=3.12** plus OS-level binaries (Tesseract OCR, Chrome/Chromium/Edge or Playwright Chromium, and optional local Ollama on `http://127.0.0.1:11434`).

### Python Package (uv or pip)
- Local clone with `uv`: `uv sync` (creates `.venv` and installs dependencies from `pyproject.toml` / `uv.lock`)
- Direct from GitHub with `uv`: `uv tool install git+https://github.com/mdfaisalpapa/ireps-helper.git`
- Local clone with `pip`: `python3 -m venv .venv && .venv/bin/pip install -e .` (or install `requirements.txt` first via `.venv/bin/pip install -r requirements.txt && .venv/bin/pip install --no-build-isolation --no-deps -e .`)
- Direct from GitHub with `pip`: `pip install git+https://github.com/mdfaisalpapa/ireps-helper.git`
- Optional barcode/CV support (`checks_bidder_docs.py`): `pip install -e ".[cv]"` (or `uv sync --extra cv`)

### OS Binaries by Platform
- **Linux (Debian/Ubuntu/Mint):**
  - Python & venv: `sudo apt update && sudo apt install -y python3-venv python3-pip`
  - Tesseract OCR: `sudo apt install -y tesseract-ocr`
  - Chrome/Playwright: install Chrome/Chromium or run `.venv/bin/playwright install chromium`
  - Optional Ollama: install Ollama for Linux and pull models (`ollama pull qwen3.5:9b`, `ollama pull qwen2.5:7b`)
- **Windows (PowerShell/CMD):**
  - Python 3.12+: `winget install Python.Python.3.12` (then `py -3.12 -m venv .venv` and `.venv\Scripts\pip install -e .`)
  - Tesseract OCR: `winget install UB-Mannheim.TesseractOCR` (ensure `tesseract.exe` is on `PATH`)
  - Chrome/Playwright: install Chrome/Edge or run `.venv\Scripts\playwright.exe install chromium`
  - Optional Ollama: `winget install Ollama.Ollama` and run `ollama serve`
- **macOS:**
  - Python 3.12+: `brew install python@3.12`
  - Tesseract OCR: `brew install tesseract`
  - Chrome/Playwright: `brew install --cask google-chrome` or `.venv/bin/playwright install chromium`
  - Optional Ollama: `brew install ollama` and run `ollama serve`

## CLI Commands

### Browser and CDP Capture
- tender-audit launch-chrome [--port PORT] [--open-portals / --no-open-portals]: Launch Chrome in CDP remote debugging mode (http://127.0.0.1:9222).
- tender-audit list-tabs: List open Chrome tabs via CDP.
- tender-audit inspect-tab INDEX: Read-only scan of main and child frames for candidate document links.
- tender-audit download-links INDEX --out DIR: Download direct HTTP/HTTPS document links using session cookies.
- tender-audit capture-ireps INDEX --out DIR: Read-only capture of IREPS TC Minutes page and onclick-linked PDFs/views.
- tender-audit capture-uvam INDEX --out DIR [--item-id ID]: Download live RDSO/UVAM Vendor Directory via authenticated IREPS CDP session.
- tender-audit capture-eoffice INDEX --out DIR: Read-only capture of eOffice test frame text and embedded viewer iframe.
- tender-audit fetch-po [PO_NO] [--ma ID] [--poview SRC] [--rly RLY] [--year YYYY] [--date DD-MON-YY] [--out DIR] [--force]: Download an IREPS PO PDF, Modification Advice PDF, or full POVIEW bundle.

### Extraction, Deterministic Checks and Audit
- tender-audit extract FOLDER: Extract PDFs in a folder to _extracted/*.md with OCR fallback.
- tender-audit check FOLDER [--allow-incomplete]: Run Python-only deterministic checks and output VERIFIED_FACTS.md and VERIFIED_FACTS.html.
- tender-audit case-history FOLDER [--model / -m MODEL] [--force / --no-force]: Generate standalone CASE_HISTORY.md and CASE_HISTORY.html from eOffice notings using local Ollama.
- tender-audit audit FOLDER [--tc-file FILE] [--model MODEL] [--think / --no-think] [--include-all / --no-include-all] [--dry-run] [--python-only]: Run streaming Ollama audit (or --python-only) and write AUDIT_REPORT.md / VERIFIED_FACTS.md.
- tender-audit draft-tcm FOLDER: Generate a TC Minutes draft from verified source documents.
- tender-audit learn-tcm FOLDER: Learn precedents, rates, and recurring audit flags into _common_docs/.
- tender-audit menu: Interactive step-by-step guided menu for capture, extraction, and auditing.

## Post-Install Check & Running Tests

Verify CLI entry point, OCR availability, and the unit test suite:

.venv/bin/tender-audit --help
.venv/bin/python -c "import shutil; print('tesseract:', shutil.which('tesseract'))"
.venv/bin/python -m unittest discover -s tests -v

You can also run individual test files directly:

.venv/bin/python tests/test_checks.py
.venv/bin/python tests/test_ireps_po.py
