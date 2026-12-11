"""Tender Audit launcher: update check, CDP browser session, Playwright extraction, and report generation."""

from __future__ import annotations

import importlib
import os
import re
import select
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from bootstrap import DEFAULT_SERVER_URL, sync_compiled_module

BASE_DIR = Path(__file__).resolve().parent
APP_DIR = BASE_DIR / "app"
REPORTS_DIR = BASE_DIR / "reports"
PROFILE_DIR = BASE_DIR / "BrowserProfile"
CDP_PORT = 9222


def _find_browser_executable() -> str:
    candidates = []
    if sys.platform == "win32":
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ]
    elif sys.platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    else:
        candidates = ["google-chrome", "chromium", "chromium-browser", "microsoft-edge"]

    for cand in candidates:
        if os.path.sep in cand:
            if Path(cand).is_file():
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    raise FileNotFoundError("No supported Chrome/Edge executable found.")


def _launch_browser(ireps_url: str, eoffice_url: str) -> subprocess.Popen[bytes]:
    exe = _find_browser_executable()
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        f"--user-data-dir={PROFILE_DIR}",
        f"--remote-debugging-port={CDP_PORT}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if sys.platform.startswith("linux"):
        cmd.append("--no-sandbox")
    cmd.extend([ireps_url, eoffice_url])
    return subprocess.Popen(cmd)


def _extract_tender_id(text: str) -> str | None:
    m = re.search(r"\b(\d{7,8}[A-Z]?)\b", text or "")
    return m.group(1) if m else None


def _is_cdp_ready(port: int = CDP_PORT) -> bool:
    url = f"http://127.0.0.1:{port}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=1.0) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _wait_for_cdp_ready(proc: subprocess.Popen[bytes], port: int = CDP_PORT, timeout_s: float = 20.0) -> None:
    url = f"http://127.0.0.1:{port}/json/version"
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Browser exited before CDP port {port} opened (exit code {proc.returncode}).")
        if _is_cdp_ready(port):
            return
        time.sleep(0.25)
    raise TimeoutError(f"Timed out waiting for CDP endpoint {url} after {timeout_s}s.")


def _ensure_urls_open(browser, ireps_url: str, eoffice_url: str) -> None:
    contexts = browser.contexts
    if not contexts:
        return
    ctx = contexts[0]
    existing_urls = [(p.url or "").lower() for p in ctx.pages]
    if not any("ireps" in u for u in existing_urls):
        page = ctx.new_page()
        page.goto(ireps_url, wait_until="domcontentloaded")
    if not any("eoffice" in u for u in existing_urls):
        page = ctx.new_page()
        page.goto(eoffice_url, wait_until="domcontentloaded")


def _list_local_tenders() -> list[Path]:
    tenders_dir = BASE_DIR / "tenders"
    if not tenders_dir.is_dir():
        fallback = Path.home() / "tenders"
        if fallback.is_dir():
            tenders_dir = fallback
        else:
            return []
    return sorted((p for p in tenders_dir.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)


def _prompt_local_tender_selection() -> Path | None:
    candidates = _list_local_tenders()
    if not candidates:
        print("No tender folders found in ./tenders.")
        return None
    print("\nAvailable tenders in ./tenders:")
    for idx, folder in enumerate(candidates, start=1):
        print(f"  {idx}. {folder.name} ({folder})")
    print("  w. Continue waiting for matching browser tabs")
    print("  q. Quit")
    while True:
        choice = input("Select tender number (or w/q): ").strip().lower()
        if choice == "q":
            raise SystemExit(0)
        if choice == "w":
            return None
        if choice.isdigit():
            pos = int(choice)
            if 1 <= pos <= len(candidates):
                return candidates[pos - 1]
        print("Invalid selection. Enter a number from the list, w to keep waiting, or q to quit.")


def _wait_for_matching_tabs(browser, timeout_s: int = 300, notice_after_s: float = 60.0) -> tuple[object, object, str | Path]:
    """Wait until both IREPS and eOffice pages match, or let user stop probing to pick from ./tenders."""
    start_ts = time.time()
    deadline = start_ts + timeout_s
    notified = False
    last_status_ts = 0.0
    while time.time() < deadline:
        now = time.time()
        if not notified and (now - start_ts) >= notice_after_s:
            notified = True
            print("\nPlease open the tender files in both eOffice and IREPS.")
            print("Continuing to verify tabs. Press 's' + Enter to stop probing and check ./tenders.")
        elif notified and (now - last_status_ts) >= 15.0:
            last_status_ts = now
            print("Still waiting for matching IREPS and eOffice tender tabs... (press 's' + Enter to check ./tenders)")

        ireps_page = None
        eoffice_page = None
        for ctx in browser.contexts:
            for page in ctx.pages:
                url = (page.url or "").lower()
                if "ireps" in url:
                    ireps_page = page
                elif "eoffice" in url:
                    eoffice_page = page
        if ireps_page is not None and eoffice_page is not None:
            ireps_tid = _extract_tender_id(ireps_page.title() + " " + ireps_page.url)
            eo_tid = _extract_tender_id(eoffice_page.title() + " " + eoffice_page.url)
            if ireps_tid and eo_tid and ireps_tid == eo_tid:
                return ireps_page, eoffice_page, ireps_tid
        if notified and ireps_page is not None and eoffice_page is None:
            ireps_tid = _extract_tender_id(ireps_page.title() + " " + ireps_page.url)
            if ireps_tid:
                return ireps_page, None, ireps_tid

        if notified and sys.stdin is not None and sys.stdin.isatty():
            readable, _, _ = select.select([sys.stdin], [], [], 0.25)
            if readable:
                line = sys.stdin.readline().strip().lower()
                if line in {"s", "t", ""}:
                    selected = _prompt_local_tender_selection()
                    if selected is not None:
                        return None, None, selected
                    notified = False
                    start_ts = time.time()
        else:
            time.sleep(0.25)
    raise TimeoutError("Timed out waiting for matching IREPS and eOffice tender views.")


def main() -> int:
    server_url = os.environ.get("TENDER_AUDIT_SERVER", DEFAULT_SERVER_URL)
    try:
        sync_compiled_module(BASE_DIR, server_url)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Update check skipped ({exc}); continuing with local module.")

    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    core = importlib.import_module("tender_audit_core")

    ireps_url = os.environ.get("IREPS_URL", "https://www.ireps.gov.in/")
    eoffice_url = os.environ.get("EOFFICE_URL", "https://eoffice.railnet.gov.in/")
    if _is_cdp_ready(CDP_PORT):
        proc = None
    else:
        proc = _launch_browser(ireps_url, eoffice_url)
        _wait_for_cdp_ready(proc, CDP_PORT)

    from playwright.sync_api import sync_playwright  # type: ignore

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        if proc is None:
            _ensure_urls_open(browser, ireps_url, eoffice_url)
        ireps_page, eoffice_page, target = _wait_for_matching_tabs(browser)
        if isinstance(target, Path):
            tender_id = target.name
            context_data = {"tender_id": tender_id, "tender_folder": str(target)}
        else:
            tender_id = target
            eo_avail = eoffice_page is not None
            context_data = {
                "tender_id": tender_id,
                "eoffice_available": eo_avail,
                "ireps_url": ireps_page.url,
                "eoffice_url": eoffice_page.url if eo_avail else "",
                "ireps_html": ireps_page.content(),
                "eoffice_html": eoffice_page.content() if eo_avail else "",
                "ireps_cookies": ireps_page.context.cookies(),
            }
        md_report, html_report = core.run_audit_from_session(context_data)

    md_path = REPORTS_DIR / f"{tender_id}_VERIFIED_FACTS.md"
    html_path = REPORTS_DIR / f"{tender_id}_VERIFIED_FACTS.html"
    md_path.write_text(md_report, encoding="utf-8")
    html_path.write_text(html_report, encoding="utf-8")
    webbrowser.open(html_path.as_uri())

    if proc is not None and proc.poll() is None:
        print(f"Report written to {html_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
