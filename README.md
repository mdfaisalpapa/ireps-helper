# tender-audit

Read-only tender document inspection, PDF/OCR extraction, and local audit workbench for IREPS, eOffice, and Tender Committee (TC) files.

## Setup

- Python >=3.12
- Install dependencies from requirements.txt or pyproject.toml
- Install OS binaries separately: Tesseract OCR (tesseract-ocr), Chrome/Edge or Playwright browsers, and optional local Ollama on http://127.0.0.1:11434

## CLI

- tender-audit list-tabs
- tender-audit inspect-tab 0
- tender-audit audit /path/to/tender_folder
