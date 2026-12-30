"""Read-only Chrome DevTools Protocol (CDP) helpers for tab inspection and document fetching."""

from __future__ import annotations

import html as html_lib
import json
import os
import platform
import re
import shutil
import subprocess
import time
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import urlopen

from playwright.sync_api import Browser, Error as PlaywrightError, Page, sync_playwright

from tender_audit.logging_utils import attach_tender_log, get_logger

logger = get_logger(__name__)

CDP_URL = "http://127.0.0.1:9222"

IGNORED_BOILERPLATE_PDFS = {
    "AboutUs.pdf",
    "Copyright.pdf",
    "Disclamier_en.pdf",
    "PrivacyPolicy.pdf",
    "TermsAndCondition.pdf",
}


def _find_common_docs_dir(target_dir: Path) -> Path | None:
    """Locate the shared _common_docs directory (sibling of tender folder or ~/tenders/_common_docs)."""
    candidates = [
        target_dir.parent / "_common_docs",
        Path("~/tenders/_common_docs").expanduser(),
    ]
    for c in candidates:
        if (c / "manifest.json").is_file():
            return c
    return None


def _common_nit_attachments_to_skip(md_text: str, target_dir: Path) -> set[str]:
    """Return attached PDF filenames from viewDocsDetails that match _common_docs/manifest.json."""
    common_dir = _find_common_docs_dir(target_dir)
    if not common_dir or not md_text:
        return set()
    try:
        manifest = json.loads((common_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read common manifest in %s: %s", common_dir, exc)
        return set()
    entries = manifest.get("common_attachments", [])
    skip_files: set[str] = set()
    for line in md_text.splitlines():
        if ".pdf" not in line.lower() or "|" not in line:
            continue
        cols = [c.strip() for c in line.split("|") if c.strip()]
        pdf_col = next((c for c in cols if c.lower().endswith(".pdf")), None)
        if not pdf_col:
            continue
        desc = " ".join(c for c in cols if c != pdf_col and not c.isdigit())
        for entry in entries:
            cfile = entry.get("canonical_file", "")
            if not cfile or not (common_dir / cfile).is_file():
                continue
            for pat in entry.get("match_patterns", []):
                if re.search(pat, desc, re.IGNORECASE):
                    skip_files.add(pdf_col)
                    print(f"[common_docs] Skipping standard NIT attachment '{pdf_col}' ({desc}) -> {cfile}", flush=True)
                    break
            if pdf_col in skip_files:
                break
    return skip_files

_INSPECT_PATTERN = re.compile(
    r"(\.pdf|\.xlsx?|\.docx?|download|view|attach|minutes|\btc\b)",
    re.IGNORECASE,
)
_DOWNLOAD_URL_PATTERN = re.compile(
    r"(\.pdf|\.xlsx?|\.docx?|download)",
    re.IGNORECASE,
)

_FRAME_SCAN_JS = """
() => {
    const results = [];
    const seen = new Set();
    const nodes = document.querySelectorAll('a[href], iframe[src], [onclick]');
    for (const el of nodes) {
        const tag = el.tagName.toLowerCase();
        const rawUrl = el.getAttribute('href') || el.getAttribute('src') || '';
        const onclick = el.getAttribute('onclick') || '';
        const text = (el.innerText || el.textContent || el.getAttribute('title') || '').trim().replace(/\\s+/g, ' ');
        const key = `${tag}|${rawUrl}|${onclick}|${text}`;
        if (seen.has(key)) continue;
        seen.add(key);
        results.push({ tag, rawUrl, onclick, text });
    }
    return results;
}
"""


def _cdp_alive(port: int = 9222) -> bool:
    try:
        with urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as resp:
            return resp.status == 200
    except (OSError, URLError, ValueError) as exc:
        logger.debug("CDP alive probe failed on port %d: %s", port, exc)
        return False


def _find_chrome_executable() -> str | None:
    """Locate Chrome / Chromium executable for Windows, Linux, or macOS."""
    sys_name = platform.system()
    candidates: list[str] = []
    if sys_name == "Windows":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        prog86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        candidates.extend([
            str(Path(prog) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(prog86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe") if local_app else "",
            shutil.which("chrome") or "",
            shutil.which("chrome.exe") or "",
            shutil.which("msedge.exe") or "",
        ])
    elif sys_name == "Darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            shutil.which("google-chrome") or "",
        ])
    else:
        candidates.extend([
            shutil.which("google-chrome") or "",
            shutil.which("google-chrome-stable") or "",
            shutil.which("chromium") or "",
            shutil.which("chromium-browser") or "",
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
        ])
    for c in candidates:
        if c and Path(c).is_file():
            return c
    return None


DEFAULT_PORTAL_URLS = (
    "https://www.ireps.gov.in/epsr/jsp/admin/home/logon.jsp",
    "https://sr.eoffice.railnet.gov.in/",
)


def _open_missing_portals(port: int, urls: tuple[str, ...]) -> list[str]:
    """Open any portal URL not already open in CDP Chrome."""
    opened: list[str] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            existing_urls = [p.url.lower() for p in _iter_pages(browser)]
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            for u in urls:
                host = urlparse(u).netloc.lower()
                if not any(host in ex for ex in existing_urls):
                    pg = ctx.new_page()
                    pg.goto(u, wait_until="domcontentloaded", timeout=15000)
                    opened.append(u)
    except PlaywrightError as exc:
        logger.warning("Failed to open default tabs via CDP http://127.0.0.1:%s: %s", port, exc)
    return opened


def launch_chrome_cdp(
    port: int = 9222,
    user_data_dir: Path | None = None,
    open_portals: bool = True,
) -> tuple[bool, str]:
    """Launch Chrome in detached CDP mode cross-platform (Windows / Linux / macOS), opening IREPS & eOffice."""
    if _cdp_alive(port):
        opened = _open_missing_portals(port, DEFAULT_PORTAL_URLS) if open_portals else []
        extra = f" (opened: {', '.join(opened)})" if opened else ""
        return True, f"Chrome CDP is already running on http://127.0.0.1:{port}{extra}"

    exe = _find_chrome_executable()
    if not exe:
        return False, f"Chrome/Chromium executable not found on {platform.system()}. Please install Chrome or launch it manually with --remote-debugging-port={port}."

    profile_dir = (user_data_dir or (Path.home() / ".chrome-tender-cdp")).expanduser().resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)

    args = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if open_portals:
        args.extend(DEFAULT_PORTAL_URLS)
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if platform.system() == "Windows":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | getattr(subprocess, "DETACHED_PROCESS", 0x8)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True

    try:
        subprocess.Popen(args, **kwargs)
    except OSError as exc:
        return False, f"Failed to launch Chrome executable '{exe}': {exc}"

    for _ in range(12):
        time.sleep(0.5)
        if _cdp_alive(port):
            portal_note = " with IREPS & eOffice tabs" if open_portals else ""
            return True, f"Launched Chrome CDP ({platform.system()}) on http://127.0.0.1:{port}{portal_note} using '{exe}'"

    return False, f"Started '{exe}' on {platform.system()}, but CDP port {port} did not respond within 6s. If Chrome was already open without CDP, close all Chrome windows or check profile '{profile_dir}'."


def _iter_pages(browser: Browser) -> list[Page]:
    """Return all open pages across all browser contexts in deterministic order."""
    pages: list[Page] = []
    for ctx in browser.contexts:
        pages.extend(ctx.pages)
    return pages


def _get_page_by_index(browser: Browser, tab_index: int) -> Page:
    """Return the page at tab_index or raise IndexError."""
    pages = _iter_pages(browser)
    if tab_index < 0 or tab_index >= len(pages):
        raise IndexError(f"Tab index {tab_index} out of range (0..{max(0, len(pages) - 1)}).")
    return pages[tab_index]


def list_tabs(cdp_url: str = CDP_URL) -> list[dict[str, Any]]:
    """List index, title, and URL for every open page across CDP browser contexts."""
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        tabs: list[dict[str, Any]] = []
        for idx, page in enumerate(_iter_pages(browser)):
            try:
                title = page.title()
            except PlaywrightError as exc:
                logger.debug("Failed to read tab title at index %d: %s", idx, exc)
                title = ""
            tabs.append({"index": idx, "title": title, "url": page.url})
        return tabs


def detect_open_tenders(cdp_url: str = CDP_URL) -> dict[str, Any]:
    """Read-only probe of open CDP tabs to auto-detect IREPS Tender No and verify eOffice match."""
    info: dict[str, Any] = {
        "ireps_index": None,
        "tender_no": None,
        "eoffice_index": None,
        "eoffice_comp_no": None,
        "eoffice_subject": None,
        "eoffice_matches": None,
    }
    ireps_candidates: list[tuple[int, bool, str | None]] = []
    eo_head = ""
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        for idx, page in enumerate(_iter_pages(browser)):
            url = page.url or ""
            host = (urlparse(url).hostname or "").lower()
            if host == "ireps.gov.in" or host.endswith(".ireps.gov.in"):
                is_tcm = "tcminutes" in url.lower()
                tno: str | None = None
                try:
                    if not is_tcm:
                        is_tcm = "tc minutes" in (page.title() or "").lower()
                    txt = page.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 6000) : ''")
                    m = re.search(r"Tender\s*No[\s:]+([A-Za-z0-9-]+)", txt, re.I)
                    if m:
                        tno = m.group(1).strip()
                except PlaywrightError as exc:
                    logger.debug("Failed to probe IREPS tab %d: %s", idx, exc)
                ireps_candidates.append((idx, is_tcm, tno))
            elif "eoffice" in url.lower() and info["eoffice_index"] is None:
                info["eoffice_index"] = idx
                try:
                    tf = next((f for f in page.frames if f.name == "test"), page.main_frame)
                    txt = tf.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText.slice(0, 1500) : ''")
                    m_comp = re.search(r"Computer\s*No:\s*(\d+)", txt, re.I)
                    if m_comp:
                        info["eoffice_comp_no"] = m_comp.group(1).strip()
                    m_subj = re.search(r"Subject:\s*([^\n]+)", txt, re.I)
                    if m_subj:
                        info["eoffice_subject"] = m_subj.group(1).strip()[:140]
                    eo_head = txt
                except PlaywrightError as exc:
                    logger.debug("Failed to probe eOffice tab %d: %s", idx, exc)

    def _matches_eo(cand_tno: str | None) -> bool:
        if not cand_tno or not eo_head:
            return False
        base_tno = re.sub(r"[A-Za-z]+$", "", cand_tno)
        cand_pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(cand_tno)}(?![A-Za-z0-9])", re.I)
        if cand_pat.search(eo_head):
            return True
        if base_tno and len(base_tno) >= 5:
            return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(base_tno)}(?![A-Za-z0-9])", eo_head))
        return False

    if ireps_candidates:
        # Prefer TC Minutes tab (especially matching open eOffice), then any IREPS tab matching eOffice
        ireps_candidates.sort(
            key=lambda c: (
                0 if (c[1] and _matches_eo(c[2])) else
                1 if c[1] else
                2 if _matches_eo(c[2]) else
                3,
                -c[0],
            )
        )
        best_idx, _, best_tno = ireps_candidates[0]
        info["ireps_index"] = best_idx
        info["tender_no"] = best_tno

    tno = info.get("tender_no")
    if tno and eo_head:
        info["eoffice_matches"] = _matches_eo(tno)
    return info


def _scan_page_candidates(page: Page) -> list[dict[str, str]]:
    """Scan main frame and all child frames in read-only mode for candidate document links."""
    candidates: list[dict[str, str]] = []
    for frame in page.frames:
        frame_url = frame.url or page.url
        try:
            items = frame.evaluate(_FRAME_SCAN_JS)
        except PlaywrightError as exc:
            logger.debug("Frame scan failed on %s: %s", frame_url, exc)
            continue
        for item in items:
            raw_url = item.get("rawUrl", "")
            onclick = item.get("onclick", "")
            text = item.get("text", "")
            tag = item.get("tag", "")
            haystack = f"{raw_url} {onclick} {text}"
            is_link_or_frame = tag in ("a", "iframe") and bool(raw_url)
            if not (_INSPECT_PATTERN.search(haystack) or (tag == "iframe" and is_link_or_frame)):
                continue
            resolved_url = (
                urljoin(frame_url, raw_url)
                if raw_url and not raw_url.startswith(("javascript:", "mailto:", "#"))
                else raw_url
            )
            candidates.append(
                {
                    "frame_url": frame_url,
                    "tag": tag,
                    "text": text[:160],
                    "url": resolved_url,
                    "onclick": onclick[:160],
                }
            )
    return candidates


def inspect_tab(tab_index: int, cdp_url: str = CDP_URL) -> list[dict[str, str]]:
    """Inspect a tab's main frame and child frames in strictly read-only mode."""
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        page = _get_page_by_index(browser, tab_index)
        return _scan_page_candidates(page)


def _filename_from_response(url: str, headers: dict[str, str], index: int) -> str:
    """Derive a safe local filename from Content-Disposition or the URL path."""
    disp = headers.get("content-disposition", "")
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disp, re.IGNORECASE)
    if match:
        name = Path(unquote(match.group(1))).name
    else:
        parsed_name = Path(unquote(urlparse(url).path)).name
        name = parsed_name or f"document_{index}"
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return sanitized or f"document_{index}"


def download_links(
    tab_index: int,
    out_dir: str | Path,
    cdp_url: str = CDP_URL,
) -> list[Path]:
    """Fetch direct http/https document URLs from a tab using authenticated context cookies."""
    target_dir = Path(out_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    with attach_tender_log(target_dir):
        return _download_links_impl(tab_index, target_dir, cdp_url=cdp_url)


def _download_links_impl(
    tab_index: int,
    target_dir: Path,
    cdp_url: str = CDP_URL,
) -> list[Path]:
    saved: list[Path] = []

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        page = _get_page_by_index(browser, tab_index)
        candidates = _scan_page_candidates(page)

        urls: list[str] = []
        seen_urls: set[str] = set()
        for item in candidates:
            url = item.get("url", "")
            if not url.startswith(("http://", "https://")):
                continue
            if not _DOWNLOAD_URL_PATTERN.search(url):
                continue
            if url not in seen_urls:
                seen_urls.add(url)
                urls.append(url)

        for idx, url in enumerate(urls, start=1):
            if Path(unquote(urlparse(url).path)).name in IGNORED_BOILERPLATE_PDFS:
                continue
            resp = page.context.request.get(url)
            if not resp.ok:
                continue
            filename = _filename_from_response(url, resp.headers, idx)
            dest = target_dir / filename
            if dest.exists():
                dest = target_dir / f"{dest.stem}_{idx}{dest.suffix}"
            dest.write_bytes(resp.body())
            saved.append(dest)

    return saved


_IREPS_BASE = "https://www.ireps.gov.in"
_IREPS_ONCLICK_URL_RE = re.compile(
    r"""['"]((?:/ireps/|/epsn/|/epsr/)[^'"]+)['"]""",
    re.IGNORECASE,
)
_IREPS_ALLOW_RE = re.compile(
    r"(viewNitPdf|ViewTenderWisePDFAction|viewCorrigendum|viewDocsDetails|tsViewPage|Tabulation|TBSupplierListAction|\.pdf)",
    re.IGNORECASE,
)
_IREPS_MUTATING_RE = re.compile(r"\b(saveDoc|convenorActions|addComment)\b", re.IGNORECASE)
_NESTED_PDF_RE = re.compile(
    r"""(?:href|src|window\.open)\s*[=(]\s*['"]([^'"]+\.pdf(?:\?[^'"]*)?)['"]""",
    re.IGNORECASE,
)
_TABULATION_LINK_RE = re.compile(
    r"""['"]((?:https?://[^'"]+|/(?:ireps|epsn|epsr)/[^'"]+)(?:\.pdf|viewDocs|download|showOffer)[^'"]*)['"]""",
    re.IGNORECASE,
)
_BIDDER_DOC_CALL_RE = re.compile(
    r"""downloadBidderDoc\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*\)""",
)
_BIDDER_DOC_BASE_RE = re.compile(
    r"""function\s+downloadBidderDoc[^}]*?['"](/(?:ireps|epsn|epsr)/[^'"]+)['"]""",
    re.S,
)
_BID_OFFER_URL_RE = re.compile(
    r"""['"](/(?:ireps|epsn|epsr)/supply/bid/bidOfferSupply\.do\?[^'"]+)['"]""",
    re.IGNORECASE,
)

_IREPS_SNAPSHOT_JS = """
() => {
    const sections = [];
    const title = document.title || '';
    sections.push('# ' + title + '\\n');
    sections.push('URL: ' + window.location.href + '\\n');

    const bodyText = (document.body && document.body.innerText) ? document.body.innerText.trim() : '';
    if (bodyText) {
        sections.push('## Rendered Page Text\\n\\n' + bodyText + '\\n');
    }

    const ckDivs = document.querySelectorAll('[id^="dataDiv"], [contenteditable="true"]');
    if (ckDivs.length > 0) {
        sections.push('## Bidder / CKEditor Sections\\n');
        for (const div of ckDivs) {
            const id = div.id || 'section';
            const txt = (div.innerText || div.textContent || '').trim();
            if (txt) {
                sections.push('### ' + id + '\\n\\n' + txt + '\\n');
            }
        }
    }
    return sections.join('\\n');
}
"""

_ONCLICK_SCAN_JS = """
() => {
    const out = [];
    for (const el of document.querySelectorAll('[onclick]')) {
        const onclick = el.getAttribute('onclick') || '';
        const text = (el.innerText || el.getAttribute('title') || '').trim().replace(/\\s+/g, ' ');
        if (onclick) out.push({ onclick, text });
    }
    return out;
}
"""

_IFRAME_SRC_JS = """
() => {
    return Array.from(document.querySelectorAll('iframe[src]')).map(f => ({
        name: f.getAttribute('name') || '',
        id: f.getAttribute('id') || '',
        src: f.getAttribute('src') || ''
    }));
}
"""


class _TextExtractor(HTMLParser):
    """Minimal read-only HTML-to-text extractor."""

    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("script", "style", "noscript"):
            self._skip = True
        elif tag.lower() in ("br", "p", "tr", "div", "li", "h1", "h2", "h3", "h4"):
            self._parts.append("\n")
        elif tag.lower() in ("td", "th"):
            self._parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style", "noscript"):
            self._skip = False

    def handle_data(self, data: str) -> None:
        if not self._skip:
            stripped = data.strip()
            if stripped:
                self._parts.append(stripped + " ")

    def get_text(self) -> str:
        raw = "".join(self._parts)
        return re.sub(r"\n{3,}", "\n\n", raw).strip()


def _html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    return parser.get_text()


def _safe_stem(url: str, fallback: str) -> str:
    parsed = urlparse(url)
    name = Path(unquote(parsed.path)).stem or fallback
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def _save_response(
    page: Page,
    url: str,
    target_dir: Path,
    base_name: str,
    saved: list[Path],
    seen_urls: set[str],
    recurse_html: bool = True,
    overwrite: bool = False,
    nested_dir: Path | None = None,
) -> None:
    """Fetch url via authenticated GET and save as PDF or HTML+MD (with 1-level PDF extraction)."""
    url_name = Path(unquote(urlparse(url).path)).name
    if url_name in IGNORED_BOILERPLATE_PDFS:
        return
    if not overwrite and url_name.lower().endswith(".pdf"):
        sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", url_name)
        existing = target_dir / sanitized
        if existing.exists() and existing.stat().st_size > 0:
            return
    resp = page.context.request.get(url)
    if not resp.ok:
        return

    target_dir.mkdir(parents=True, exist_ok=True)
    ctype = resp.headers.get("content-type", "").lower()
    body = resp.body()
    is_pdf = "application/pdf" in ctype or urlparse(url).path.lower().endswith(".pdf") or body.startswith(b"%PDF")

    if is_pdf:
        if not body.startswith(b"%PDF"):
            if b"<title>Login-" in body or b"Login-" in body[:1000]:
                raise RuntimeError(f"IREPS session expired while downloading {url} (received HTML login page)")
            return
        filename = _filename_from_response(url, resp.headers, len(saved) + 1)
        if not filename.lower().endswith(".pdf"):
            filename = f"{base_name}.pdf"
        dest = target_dir / filename
        if dest.exists() and dest.stat().st_size > 0 and not overwrite:
            return
        dest.write_bytes(body)
        saved.append(dest)
        return

    if "text/html" in ctype or "text/plain" in ctype or not ctype:
        html_text = body.decode("utf-8", errors="replace")
        if "<title>Login-" in html_text and "Indian Railways" in html_text:
            raise RuntimeError(
                f"IREPS session expired while fetching {url}. "
                "Please refresh/log in again in Chrome (Tender CDP) and re-run Capture."
            )
        html_dest = target_dir / f"{base_name}.html"
        html_dest.write_text(html_text, encoding="utf-8")
        saved.append(html_dest)

        md_text = _html_to_text(html_text)
        if md_text:
            md_dest = html_dest.with_suffix(".md")
            md_dest.write_text(f"# {base_name}\n\nSource: {url}\n\n{md_text}\n", encoding="utf-8")
            saved.append(md_dest)

        if recurse_html:
            sub_dir = nested_dir or target_dir
            skip_common = _common_nit_attachments_to_skip(md_text, target_dir) if "viewdocsdetails" in url.lower() else set()
            if "viewcorrigendum" in url.lower():
                corr_dir = target_dir / "corrigenda"
                for idx_c, m_c in enumerate(
                    re.finditer(r"(\/epsr\/(?:supply|works)\/(?:rfq\/)?viewCorrigendum\.do\?[^'\"\s>]+corrigendumId=\d+[^'\"\s>]*)", html_text, re.I),
                    1,
                ):
                    c_url = urljoin(_IREPS_BASE, html_lib.unescape(m_c.group(1)))
                    if c_url not in seen_urls:
                        seen_urls.add(c_url)
                        _save_response(page, c_url, corr_dir, f"corrigendum_{idx_c:02d}", saved, seen_urls, recurse_html=True, overwrite=False)
                # Also detect JS calls like viewCorri('5588001','...','12345') or openCorrigendum('12345')
                m_nit = re.search(r"nitId=(\d+)", url, re.I)
                nit_id = m_nit.group(1) if m_nit else ""
                for idx_c, m_cid in enumerate(re.finditer(r"(?:viewCorri|openCorrigendum|showCorri)\w*\(([^)]+)\)", html_text, re.I), 1):
                    args = [a.strip().strip("'\"") for a in m_cid.group(1).split(",")]
                    cid = next((a for a in reversed(args) if a.isdigit()), "")
                    if cid and nit_id:
                        c_url = urljoin(_IREPS_BASE, f"/epsr/supply/viewCorrigendum.do?activity=displayPubCorri&nitId={nit_id}&corrigendumId={cid}")
                        if c_url not in seen_urls:
                            seen_urls.add(c_url)
                            _save_response(page, c_url, corr_dir, f"corrigendum_{idx_c:02d}_{cid}", saved, seen_urls, recurse_html=True, overwrite=False)
            pattern = _TABULATION_LINK_RE if nested_dir is not None else _NESTED_PDF_RE
            for match in pattern.finditer(html_text):
                nested_raw = html_lib.unescape(match.group(1))
                nested_fname = Path(unquote(urlparse(nested_raw).path)).name
                if nested_fname in IGNORED_BOILERPLATE_PDFS or nested_fname in skip_common:
                    continue
                nested_url = urljoin(url, nested_raw)
                if nested_url not in seen_urls and nested_url.startswith(("http://", "https://")):
                    seen_urls.add(nested_url)
                    _save_response(
                        page,
                        nested_url,
                        sub_dir,
                        _safe_stem(nested_url, f"nested_{len(saved) + 1}"),
                        saved,
                        seen_urls,
                        recurse_html=False,
                        overwrite=False,
                    )
            if nested_dir is not None:
                base_match = _BIDDER_DOC_BASE_RE.search(html_text)
                if base_match:
                    base_prefix = base_match.group(1).rstrip("/")
                    calls = _BIDDER_DOC_CALL_RE.findall(html_text)
                    total_calls = len(calls)
                    ts = datetime.now().strftime("%H:%M:%S")
                    print(
                        f"[{ts}] Downloading up to {total_calls} bidder docs into {nested_dir.name}/ "
                        f"(est. ~1-2 min if uncached)...",
                        flush=True,
                    )
                    for b_idx, (bid_id, doc_id, fname) in enumerate(calls, 1):
                        if fname in IGNORED_BOILERPLATE_PDFS:
                            continue
                        doc_url = urljoin(_IREPS_BASE, f"{base_prefix}/{bid_id}/{doc_id}-{fname}")
                        if doc_url in seen_urls:
                            continue
                        seen_urls.add(doc_url)
                        safe_fname = re.sub(r"[^A-Za-z0-9._-]", "_", fname)
                        bid_dir = nested_dir / re.sub(r"[^A-Za-z0-9._-]", "_", bid_id)
                        bid_dir.mkdir(parents=True, exist_ok=True)
                        dest = bid_dir / f"{doc_id}-{safe_fname}"
                        if dest.exists() and dest.stat().st_size > 0:
                            if not safe_fname.lower().endswith(".pdf"):
                                continue
                            with dest.open("rb") as _fh:
                                if _fh.read(4) == b"%PDF":
                                    continue
                        doc_resp = page.context.request.get(doc_url)
                        if doc_resp.ok:
                            doc_body = doc_resp.body()
                            if safe_fname.lower().endswith(".pdf") and not doc_body.startswith(b"%PDF"):
                                if b"<title>Login-" in doc_body or b"Login-" in doc_body[:1000]:
                                    raise RuntimeError(
                                        f"IREPS session expired while downloading bidder doc {doc_url} (received HTML login page)"
                                    )
                                logger.warning("Skipping non-PDF payload for bidder doc %s (%d bytes)", doc_url, len(doc_body))
                                continue
                            dest.write_bytes(doc_body)
                            saved.append(dest)
                            if b_idx % 25 == 0:
                                ts_p = datetime.now().strftime("%H:%M:%S")
                                print(f"[{ts_p}] Bidder docs progress: {b_idx}/{total_calls} checked...", flush=True)

                # Capture Interactive View (bidOfferSupply.do) for each bidder when on supplier list
                offer_urls = sorted(set(html_lib.unescape(u) for u in _BID_OFFER_URL_RE.findall(html_text)))
                if offer_urls:
                    nested_dir.mkdir(parents=True, exist_ok=True)
                    for o_rel in offer_urls:
                        o_url = urljoin(_IREPS_BASE, o_rel)
                        if o_url in seen_urls:
                            continue
                        seen_urls.add(o_url)
                        m_bid = re.search(r"bidId=(\d+)", o_rel, re.I)
                        bid_tag = m_bid.group(1) if m_bid else _safe_stem(o_url, "offer")
                        md_dest = nested_dir / f"{bid_tag}_offer.md"
                        if md_dest.exists() and md_dest.stat().st_size > 0:
                            continue
                        o_resp = page.context.request.get(o_url)
                        if o_resp.ok:
                            o_html = o_resp.body().decode("utf-8", errors="replace")
                            if "<title>Login-" in o_html and "Indian Railways" in o_html:
                                raise RuntimeError("IREPS session expired while fetching bidder offer views.")
                            o_text = _html_to_text(o_html)
                            md_dest.write_text(f"# Offer {bid_tag}\n\nSource: {o_url}\n\n{o_text}\n", encoding="utf-8")
                            saved.append(md_dest)


def capture_ireps_tab(
    tab_index: int,
    out_dir: str | Path,
    cdp_url: str = CDP_URL,
) -> list[Path]:
    """Strictly read-only capture of IREPS TC Minutes page text and onclick-linked PDFs/views."""
    target_dir = Path(out_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    with attach_tender_log(target_dir):
        return _capture_ireps_tab_impl(tab_index, target_dir, cdp_url=cdp_url)


def _capture_ireps_tab_impl(
    tab_index: int,
    target_dir: Path,
    cdp_url: str = CDP_URL,
) -> list[Path]:
    saved: list[Path] = []

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        page = _get_page_by_index(browser, tab_index)

        snapshot_md = page.evaluate(_IREPS_SNAPSHOT_JS)
        tc_md_path = target_dir / "01_TC_Minutes_Page.md"
        tc_md_path.write_text(snapshot_md + "\n", encoding="utf-8")
        saved.append(tc_md_path)
        tc_html_path = target_dir / "01_TC_Minutes_Page.html"
        tc_html_path.write_text(page.content(), encoding="utf-8")
        saved.append(tc_html_path)

        urls_to_fetch: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        for frame in page.frames:
            try:
                onclick_items = frame.evaluate(_ONCLICK_SCAN_JS)
            except PlaywrightError as exc:
                logger.debug("Onclick scan failed on frame %s: %s", frame.url, exc)
                continue
            for item in onclick_items:
                onclick = item.get("onclick", "")
                if _IREPS_MUTATING_RE.search(onclick):
                    continue
                for match in _IREPS_ONCLICK_URL_RE.finditer(onclick):
                    rel_url = match.group(1)
                    if not _IREPS_ALLOW_RE.search(rel_url):
                        continue
                    if _IREPS_MUTATING_RE.search(rel_url):
                        continue
                    full_url = urljoin(_IREPS_BASE, html_lib.unescape(rel_url))
                    if full_url not in seen_urls:
                        seen_urls.add(full_url)
                        urls_to_fetch.append((full_url, _safe_stem(full_url, f"ireps_doc_{len(urls_to_fetch) + 1}")))

        for idx, (full_url, stem) in enumerate(urls_to_fetch, start=1):
            lower_url = full_url.lower()
            if "finbidsupplytabulation" in lower_url:
                base_name = "ireps_fin_tabulation"
                overwrite = True
                nested_dir = target_dir / "bidder_docs"
            elif "techbidsupplytabulation" in lower_url:
                base_name = "ireps_tech_tabulation"
                overwrite = True
                nested_dir = target_dir / "bidder_docs"
            elif "tbsupplierlistaction" in lower_url:
                base_name = "ireps_supplier_list"
                overwrite = True
                nested_dir = target_dir / "bidder_offers"
            else:
                base_name = f"ireps_{idx:02d}_{stem}"
                overwrite = False
                nested_dir = None

            _save_response(
                page,
                full_url,
                target_dir,
                base_name,
                saved,
                seen_urls,
                recurse_html=True,
                overwrite=overwrite,
                nested_dir=nested_dir,
            )

        uvam_id = extract_uvam_item_id(target_dir)
        if uvam_id:
            try:
                saved.extend(_capture_uvam_with_context(page, target_dir, uvam_id))
            except (PlaywrightError, OSError, ValueError) as exc:
                logger.warning("Live UVAM directory fetch skipped (Item ID %s): %s", uvam_id, exc)
                print(f"[warn] Live UVAM directory fetch skipped (Item ID {uvam_id}): {exc}", flush=True)

    return saved


_UVAM_DIR_URL = "https://www.ireps.gov.in/epsr/cvap/admintab/vndrDirectory.do"


def extract_uvam_item_id(tender_dir: str | Path) -> str:
    """Extract 7-digit RDSO/UVAM Item ID (e.g. '3100584', '3100594') from NIT PDF/MD or Tech Tabulation."""
    root = Path(tender_dir).expanduser().resolve()
    pats = (
        r"UVAM\s*Item\s*ref\.?[^\d]{0,40}Item\s*Id\s*[:-]+\s*(\d{5,12})",
        r"(?<!Sub\s)(?<!sub\s)RDSO\s*Item\s*ID\s*[:-]*\s*(\d{5,12})",
        r"(?<!Sub\s)(?<!sub\s)Item\s*Id\s*[:-]+\s*(\d{5,12})",
        r"U-?VAM\s*ID\s*[:-]*\s*(\d{5,12})",
        r"(?:Sub\s*Item\s*Id|RDSO\s*sub\s*Item\s*ID)\s*[:-]+\s*(\d{7,12})",
    )
    # Check NIT MD first (it cleanly separates Item Id vs Sub Item Id), then Tech Tabulation
    candidates: list[Path] = []
    if (root / "_extracted").is_dir():
        candidates.extend(sorted((root / "_extracted").glob("viewNitPdf*.md")))
    candidates.extend([
        root / "ireps_tech_tabulation.html",
        root / "ireps_tech_tabulation.md",
    ])
    for cand in candidates:
        if not cand.is_file():
            continue
        txt = cand.read_text(encoding="utf-8", errors="replace")
        for pat in pats:
            m = re.search(pat, txt, re.I)
            if m:
                val = m.group(1)
                # UVAM vndrDirectory.do indexes by 7-digit Item ID; 10-digit Sub-Item IDs start with the 7-digit Item ID
                return val[:7] if len(val) >= 9 else val
    for pdf in sorted(root.glob("viewNitPdf*.pdf")):
        try:
            import pymupdf

            doc = pymupdf.open(pdf)
            try:
                txt = "\n".join(pg.get_text("text") or "" for pg in doc[:6])
            finally:
                doc.close()
            for pat in pats:
                m = re.search(pat, txt, re.I)
                if m:
                    val = m.group(1)
                    return val[:7] if len(val) >= 9 else val
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning("Failed to extract UVAM Item ID from %s: %s", pdf, exc)
    return ""


def _capture_uvam_with_context(page: Any, target_dir: Path, item_id: str) -> list[Path]:
    """Use an authenticated IREPS Playwright context to fetch UVAM Vendor Directory for item_id."""
    saved: list[Path] = []
    if not item_id:
        return saved
    uvam_page = page.context.new_page()
    try:
        uvam_page.goto(_UVAM_DIR_URL, wait_until="domcontentloaded", timeout=20000)
        if "logon" in uvam_page.url.lower() or "login" in uvam_page.url.lower():
            raise RuntimeError(f"IREPS session not authenticated for UVAM ({uvam_page.url})")

        item_input = uvam_page.locator(
            "input[name='itemDesc'], input[name*='item' i], input[id*='item' i], input[placeholder*='item' i]"
        ).first
        if item_input.count() > 0:
            item_input.fill(item_id)
            submit_btn = uvam_page.locator(
                "input#seachbutton, input[value='Proceed' i], input[onclick*='submitSearch1' i], "
                "input[type='submit'], button[type='submit'], input[type='button'][value*='Search' i], "
                "button:has-text('Proceed'), button:has-text('Search')"
            ).first
            if submit_btn.count() > 0:
                submit_btn.click()
            else:
                item_input.press("Enter")
            uvam_page.wait_for_load_state("networkidle", timeout=15000)

        html_text = uvam_page.content()
        html_dest = target_dir / f"uvam_directory_{item_id}.html"
        html_dest.write_text(html_text, encoding="utf-8")
        saved.append(html_dest)

        body_txt = uvam_page.evaluate(
            "() => (document.body && document.body.innerText) ? document.body.innerText.trim() : ''"
        )
        md_dest = target_dir / f"uvam_directory_{item_id}.md"
        md_dest.write_text(
            f"# UVAM Vendor Directory (Item ID: {item_id})\n\nURL: {uvam_page.url}\n\n{body_txt}\n",
            encoding="utf-8",
        )
        saved.append(md_dest)
    finally:
        uvam_page.close()
    return saved


def capture_uvam_directory(
    tab_index: int,
    out_dir: str | Path,
    item_id: str = "",
    cdp_url: str = CDP_URL,
) -> list[Path]:
    """Download the live RDSO/UVAM Vendor Directory for item_id using an authenticated IREPS CDP tab."""
    target_dir = Path(out_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_id = item_id.strip() or extract_uvam_item_id(target_dir)
    if not resolved_id:
        raise ValueError(f"Could not find UVAM Item ID in {target_dir}; pass --item-id explicitly.")
    with attach_tender_log(target_dir):
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(cdp_url)
            page = _get_page_by_index(browser, tab_index)
            return _capture_uvam_with_context(page, target_dir, resolved_id)


def capture_eoffice_tab(
    tab_index: int,
    out_dir: str | Path,
    cdp_url: str = CDP_URL,
) -> list[Path]:
    """Strictly read-only capture of eOffice 'test' frame text and embedded viewer iframe."""
    target_dir = Path(out_dir).expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    with attach_tender_log(target_dir):
        return _capture_eoffice_tab_impl(tab_index, target_dir, cdp_url=cdp_url)


def _capture_eoffice_tab_impl(
    tab_index: int,
    target_dir: Path,
    cdp_url: str = CDP_URL,
) -> list[Path]:
    saved: list[Path] = []

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(cdp_url)
        page = _get_page_by_index(browser, tab_index)

        test_frame = next((f for f in page.frames if f.name == "test"), page.main_frame)
        try:
            frame_text = test_frame.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText.trim() : ''")
        except PlaywrightError as exc:
            logger.warning("Failed to evaluate eOffice test frame text: %s", exc)
            frame_text = ""

        text_path = target_dir / "eoffice_file_text.md"
        text_path.write_text(
            f"# eOffice File Text\n\nFrame URL: {test_frame.url}\n\n{frame_text}\n",
            encoding="utf-8",
        )
        saved.append(text_path)

        try:
            iframes = test_frame.evaluate(_IFRAME_SRC_JS)
        except PlaywrightError as exc:
            logger.warning("Failed to evaluate eOffice iframes: %s", exc)
            iframes = []

        seen_urls: set[str] = set()
        for idx, iframe_info in enumerate(iframes, start=1):
            src = iframe_info.get("src", "").strip()
            if not src or src == "about:blank":
                continue
            full_url = urljoin(test_frame.url or page.url, src)
            if full_url in seen_urls or not full_url.startswith(("http://", "https://")):
                continue
            seen_urls.add(full_url)

            base_name = "eoffice_viewer" if idx == 1 else f"eoffice_viewer_{idx}"
            resp = page.context.request.get(full_url)
            if not resp.ok:
                continue
            ctype = resp.headers.get("content-type", "").lower()
            body = resp.body()
            is_pdf = "application/pdf" in ctype or urlparse(full_url).path.lower().endswith(".pdf") or body.startswith(b"%PDF")
            if is_pdf:
                dest = target_dir / f"{base_name}.pdf"
                dest.write_bytes(body)
                saved.append(dest)
            else:
                html_text = body.decode("utf-8", errors="replace")
                html_dest = target_dir / f"{base_name}.html"
                html_dest.write_text(html_text, encoding="utf-8")
                saved.append(html_dest)
                md_text = _html_to_text(html_text)
                if md_text:
                    md_dest = target_dir / f"{base_name}.md"
                    md_dest.write_text(f"# {base_name}\n\nSource: {full_url}\n\n{md_text}\n", encoding="utf-8")
                    saved.append(md_dest)

        # Download eOffice Notings and Correspondence (File) separately so folio numbers tally 1:1
        def _dismiss_eoffice_modal() -> None:
            modal = test_frame.locator(".wicket-modal").first
            close_btn = test_frame.locator(".wicket-modal a.w_close")
            if close_btn.count() > 0:
                try:
                    close_btn.first.click(timeout=3000)
                except PlaywrightError as exc:
                    logger.debug("Failed to click eOffice modal close button: %s", exc)
            try:
                modal.wait_for(state="hidden", timeout=10000)
            except PlaywrightError as exc:
                logger.debug("eOffice modal wait timed out: %s", exc)
                page.wait_for_timeout(800)
            mask = test_frame.locator(".wicket-mask-dark, .wicket-mask-transparent").first
            if mask.count() > 0:
                try:
                    mask.wait_for(state="hidden", timeout=5000)
                except PlaywrightError as exc:
                    logger.debug("eOffice mask wait timed out: %s", exc)
                    page.wait_for_timeout(500)

        def _log_eoffice_warn(msg: str) -> None:
            print(msg, flush=True)
            try:
                with text_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"\n> {msg}\n")
            except OSError as exc:
                logger.warning("Failed to append eOffice warning to %s: %s", text_path, exc)

        def _download_eoffice_modal_pdf(
            dest: Path,
            match_words: tuple[str, ...],
            fallback_val: str,
            label: str,
            download_timeout_ms: int = 900_000,
            max_attempts: int = 2,
        ) -> None:
            if dest.exists() and dest.stat().st_size > 0:
                return
            pdf_btns = test_frame.locator('a[title="Generate/View PDF"]')
            if pdf_btns.count() == 0:
                _log_eoffice_warn(
                    f"[{datetime.now().strftime('%H:%M:%S')}] [warn] eOffice '{label}' PDF button ('Generate/View PDF') not found."
                )
                return

            # Some eOffice views render a dead placeholder a[title="Generate/View PDF"] with empty onclick before the real Wicket AJAX button
            pdf_btn = None
            for bi in range(pdf_btns.count()):
                cand = pdf_btns.nth(bi)
                if not cand.is_visible():
                    continue
                oc = cand.get_attribute("onclick") or ""
                if "wicketajax" in oc.lower() or oc.strip():
                    pdf_btn = cand
                    break
            if pdf_btn is None:
                pdf_btn = pdf_btns.last

            last_exc: Exception | None = None
            for attempt in range(1, max_attempts + 1):
                try:
                    _dismiss_eoffice_modal()
                    ts = datetime.now().strftime("%H:%M:%S")
                    print(
                        f"[{ts}] Downloading eOffice '{label}' PDF -> {dest.name} (attempt {attempt}/{max_attempts})...",
                        flush=True,
                    )
                    pdf_btn.click(timeout=15000)
                    modal = test_frame.locator(".wicket-modal").first
                    modal.wait_for(state="visible", timeout=15000)

                    chosen_radio = None
                    radios = test_frame.locator('.wicket-modal input[type="radio"]')
                    for r_i in range(radios.count()):
                        r_el = radios.nth(r_i)
                        r_id = r_el.get_attribute("id") or ""
                        lbl_txt = ""
                        if r_id:
                            lbl = test_frame.locator(f'.wicket-modal label[for="{r_id}"]')
                            if lbl.count() > 0:
                                lbl_txt = (lbl.first.inner_text() or "").lower()
                        if not lbl_txt:
                            lbl_txt = (r_el.locator("xpath=..").inner_text() or "").lower()
                        if not lbl_txt:
                            lbl_txt = (r_el.locator("xpath=../..").inner_text() or "").lower()
                        if any(w in lbl_txt for w in match_words):
                            chosen_radio = r_el
                            break
                    if chosen_radio is None:
                        chosen_radio = test_frame.locator(f'.wicket-modal input[type="radio"][value="{fallback_val}"]')

                    chosen_radio.wait_for(state="visible", timeout=5000)
                    chosen_radio.check()
                    ta = test_frame.locator(".wicket-modal textarea").first
                    ta.click()
                    ta.fill("")
                    ta.press_sequentially("Tender Committee Finance Member Review")
                    with page.expect_download(timeout=download_timeout_ms) as dl_info:
                        test_frame.locator('.wicket-modal input[type="button"][value="OK"]').first.click()
                    dl_info.value.save_as(dest)
                    saved.append(dest)
                    _dismiss_eoffice_modal()
                    return
                except (PlaywrightError, OSError) as exc:
                    last_exc = exc
                    logger.warning("eOffice %s PDF download attempt %d failed: %s", label, attempt, exc)
                    _dismiss_eoffice_modal()
                    if attempt < max_attempts:
                        print(
                            f"[{datetime.now().strftime('%H:%M:%S')}] [warn] Retrying eOffice {label} PDF after error: {exc}",
                            flush=True,
                        )
                        page.wait_for_timeout(1500)

            err_str = str(last_exc or "")
            if ".wicket-modal" in err_str:
                _log_eoffice_warn(
                    f"[{datetime.now().strftime('%H:%M:%S')}] [warn] eOffice '{label}' PDF dialog did not open "
                    f"(likely stale eOffice/Wicket modal state after an earlier download). "
                    f"Refresh or reopen the eOffice tab in Chrome and re-run Step 2 "
                    f"(or save manually as {dest.name})."
                )
            else:
                _log_eoffice_warn(
                    f"[{datetime.now().strftime('%H:%M:%S')}] [warn] Could not auto-download eOffice {label} PDF after {max_attempts} attempt(s): {last_exc}"
                )

        _download_eoffice_modal_pdf(target_dir / "eoffice_notings.pdf", ("noting", "note"), "1", "Notings", download_timeout_ms=300_000)
        _download_eoffice_modal_pdf(target_dir / "eoffice_correspondence.pdf", ("correspondence", "file"), "2", "Correspondence", download_timeout_ms=900_000)

    return saved
