"""Bootstrap local Tender Audit workspace, launchers, and compiled core module."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import stat
import sys
import urllib.request
from pathlib import Path

DEFAULT_SERVER_URL = os.environ.get("TENDER_AUDIT_SERVER", "http://127.0.0.1:8000")


def _platform_key() -> str:
    sys_name = sys.platform
    machine = platform.machine().lower()
    if sys_name == "win32":
        return "win32-AMD64"
    if sys_name == "darwin":
        return "darwin-arm64" if "arm" in machine or "aarch64" in machine else "darwin-x86_64"
    return "linux-x86_64"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sync_compiled_module(base_dir: Path, server_url: str) -> Path | None:
    """Download and verify platform-specific .pyd/.so from LAN server manifest.json."""
    app_dir = base_dir / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    manifest_url = f"{server_url.rstrip('/')}/manifest.json"
    with urllib.request.urlopen(manifest_url, timeout=15) as resp:
        manifest = json.loads(resp.read().decode("utf-8"))

    plat = _platform_key()
    entry = manifest.get("platforms", {}).get(plat)
    if not entry or not entry.get("module"):
        raise RuntimeError(f"No compiled module configured for platform {plat}")

    mod_name = entry["module"]
    expected_sha = (entry.get("sha256") or "").strip().lower()
    dest = app_dir / mod_name

    if dest.is_file() and expected_sha and _sha256_file(dest).lower() == expected_sha:
        return dest

    mod_url = f"{server_url.rstrip('/')}/modules/{plat}/{mod_name}"
    tmp_dest = dest.with_suffix(dest.suffix + ".tmp")
    with urllib.request.urlopen(mod_url, timeout=60) as resp:
        tmp_dest.write_bytes(resp.read())

    if expected_sha:
        actual_sha = _sha256_file(tmp_dest).lower()
        if actual_sha != expected_sha:
            tmp_dest.unlink(missing_ok=True)
            raise ValueError(f"SHA-256 mismatch for {mod_name}: expected {expected_sha}, got {actual_sha}")

    tmp_dest.replace(dest)
    return dest


def create_launchers(base_dir: Path, server_url: str) -> None:
    """Create Start_Audit.bat, Start_Audit.sh, and Start_Audit.command."""
    bat = base_dir / "Start_Audit.bat"
    bat.write_text(
        "@echo off\r\n"
        "setlocal\r\n"
        f"set \"TENDER_AUDIT_SERVER={server_url}\"\r\n"
        "\"%~dp0.venv\\Scripts\\python.exe\" \"%~dp0launcher.py\" %*\r\n",
        encoding="utf-8",
    )

    sh_body = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "DIR=\"$(cd \"$(dirname \"${BASH_SOURCE[0]}\")\" && pwd)\"\n"
        f"export TENDER_AUDIT_SERVER=\"${{TENDER_AUDIT_SERVER:-{server_url}}}\"\n"
        "\"$DIR/.venv/bin/python\" \"$DIR/launcher.py\" \"$@\"\n"
    )
    for name in ("Start_Audit.sh", "Start_Audit.command"):
        p = base_dir / name
        p.write_text(sh_body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def bootstrap(base_dir: Path | None = None, server_url: str = DEFAULT_SERVER_URL) -> None:
    """Initialize app/, reports/, BrowserProfile/, launchers, and compiled module."""
    root = (base_dir or Path(__file__).resolve().parent).resolve()
    for sub in ("app", "reports", "BrowserProfile"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    create_launchers(root, server_url)
    try:
        synced = sync_compiled_module(root, server_url)
        print(f"Synced compiled module: {synced}")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Warning: module sync skipped/failed ({exc})")


if __name__ == "__main__":
    srv = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SERVER_URL
    bootstrap(server_url=srv)
