#!/usr/bin/env bash
set -euo pipefail

SERVER_URL="${1:-${TENDER_AUDIT_SERVER:-http://127.0.0.1:8000}}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY_BIN="${PYTHON_BIN:-python3.12}"

if ! command -v "$PY_BIN" >/dev/null 2>&1; then
  PY_BIN="python3"
fi

"$PY_BIN" -m venv "$ROOT_DIR/.venv"
"$ROOT_DIR/.venv/bin/python" -m pip install --upgrade pip --no-index --find-links "$SERVER_URL/wheels/" || true
"$ROOT_DIR/.venv/bin/python" -m pip install --no-index --find-links "$SERVER_URL/wheels/" playwright pymupdf pytesseract pillow markdown-it-py
"$ROOT_DIR/.venv/bin/python" "$ROOT_DIR/bootstrap.py" "$SERVER_URL"
