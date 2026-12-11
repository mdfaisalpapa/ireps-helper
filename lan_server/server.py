"""FastAPI LAN distribution server for Tender Audit."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
MANIFEST_PATH = BASE_DIR / "manifest.json"

app = FastAPI(title="Tender Audit LAN Server", version="1.0.0")

for sub in ("wheels", "runtime", "modules"):
    d = BASE_DIR / sub
    d.mkdir(parents=True, exist_ok=True)
    app.mount(f"/{sub}", StaticFiles(directory=str(d)), name=sub)


@app.get("/manifest.json")
def get_manifest() -> JSONResponse:
    """Serve the module manifest with version and SHA-256 checksums."""
    if not MANIFEST_PATH.is_file():
        raise HTTPException(status_code=404, detail="manifest.json not found")
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    return JSONResponse(content=data)


@app.get("/install", response_class=HTMLResponse)
def install_page() -> str:
    """Serve a simple LAN installer landing page."""
    return """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Tender Audit Installer</title></head>
<body style="font-family: system-ui, sans-serif; max-width: 720px; margin: 2rem auto; line-height: 1.5;">
  <h1>Tender Audit — LAN Installer</h1>
  <p>Run one of the commands below on your workstation (no admin/sudo required):</p>
  <h3>Linux / macOS</h3>
  <pre>curl -fsSL http://&lt;LAN_HOST&gt;:8000/install.sh | bash</pre>
  <h3>Windows (PowerShell / CMD)</h3>
  <pre>install_windows.bat http://&lt;LAN_HOST&gt;:8000</pre>
</body>
</html>
"""
