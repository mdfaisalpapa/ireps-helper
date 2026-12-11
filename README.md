# tender-audit

Read-only tender document inspection, PDF/OCR extraction, and local audit workbench for IREPS, eOffice, and Tender Committee (TC) files.

## Setup

- Python >=3.12
- Install dependencies from requirements.txt or pyproject.toml (for example via .venv/bin/python -m pip install -r requirements.txt or uv sync)
- Install OS binaries separately: Tesseract OCR (tesseract-ocr), Chrome/Edge or Playwright browsers, and optional local Ollama on http://127.0.0.1:11434

## LAN Distribution and Workstation Launcher

- LAN Server (lan_server/server.py): FastAPI server exposing /manifest.json, /install HTML landing page, and static mounts for /wheels, /runtime, and /modules.
- Workstation Installers (install.sh, install_windows.bat): Create .venv, install offline/LAN wheels from SERVER_URL/wheels/, and run bootstrap.py.
- Bootstrap and Launcher (bootstrap.py, launcher.py): Sync and verify platform-specific compiled modules from /manifest.json (SHA-256 checked), generate Start_Audit.sh, Start_Audit.command, and Start_Audit.bat, connect over Chrome CDP (http://127.0.0.1:9222) or fall back to local ./tenders folders, and write VERIFIED_FACTS.md and .html files into reports/.

## CLI Commands

### Browser and CDP Capture
- tender-audit launch-chrome: Launch Chrome in CDP remote debugging mode (http://127.0.0.1:9222).
- tender-audit list-tabs: List open Chrome tabs via CDP.
- tender-audit inspect-tab INDEX: Read-only scan of main and child frames for candidate document links.
- tender-audit download-links INDEX --out DIR: Download direct HTTP/HTTPS document links using session cookies.
- tender-audit capture-ireps INDEX --out DIR: Read-only capture of IREPS TC Minutes page and onclick-linked PDFs/views.
- tender-audit capture-uvam INDEX --out DIR [--item-id ID]: Download live RDSO/UVAM Vendor Directory via authenticated IREPS CDP session.
- tender-audit capture-eoffice INDEX --out DIR: Read-only capture of eOffice test frame text and embedded viewer iframe.
- tender-audit fetch-po: Download an IREPS PO PDF, Modification Advice PDF (--ma), or full POVIEW bundle (--poview).

### Extraction, Deterministic Checks and Audit
- tender-audit extract FOLDER: Extract PDFs in a folder to _extracted/*.md with OCR fallback.
- tender-audit check FOLDER: Run Python-only deterministic checks and output VERIFIED_FACTS.md and VERIFIED_FACTS.html.
- tender-audit case-history FOLDER: Generate standalone CASE_HISTORY.md and CASE_HISTORY.html from eOffice notings using local Ollama.
- tender-audit audit FOLDER: Run streaming Ollama audit (or --python-only) and write AUDIT_REPORT.md / VERIFIED_FACTS.md.
- tender-audit draft-tcm FOLDER: Generate a TC Minutes draft from verified source documents.
- tender-audit learn-tcm FOLDER: Learn precedents, rates, and recurring audit flags into _common_docs/.
- tender-audit menu: Interactive step-by-step guided menu for capture, extraction, and auditing.

## Running Tests

Run the unit test suites directly with the virtual environment Python interpreter:

.venv/bin/python tests/test_checks.py
.venv/bin/python tests/test_ireps_po.py
