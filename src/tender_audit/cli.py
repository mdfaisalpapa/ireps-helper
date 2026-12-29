"""Typer CLI entry point for the tender-audit workbench."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import httpx
import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from tender_audit import auditor, cdp, checks, draft_tcm, parser

from tender_audit.logging_utils import get_logger

logger = get_logger(__name__)

app = typer.Typer(
    name="tender-audit",
    help="Read-only tender document inspection, PDF/OCR extraction, and local Ollama audit CLI.",
)
console = Console()


@app.command("list-tabs")
def list_tabs_cmd() -> None:
    """List open Chrome tabs via CDP (http://127.0.0.1:9222)."""
    tabs = cdp.list_tabs()
    table = Table(title="Open CDP Tabs")
    table.add_column("Index", justify="right", style="cyan")
    table.add_column("Title", style="green")
    table.add_column("URL", style="white")
    for tab in tabs:
        table.add_row(str(tab["index"]), tab["title"], tab["url"])
    console.print(table)


@app.command("inspect-tab")
def inspect_tab_cmd(
    index: int = typer.Argument(..., help="Tab index from list-tabs."),
) -> None:
    """Scan main frame and child frames of a tab in read-only mode for document links."""
    items = cdp.inspect_tab(index)
    table = Table(title=f"Candidate Document Links (Tab {index})")
    table.add_column("Tag", style="cyan")
    table.add_column("Text", style="green")
    table.add_column("URL / OnClick", style="white")
    for item in items:
        target = item["url"] or item["onclick"]
        table.add_row(item["tag"], item["text"], target)
    console.print(table)
    console.print(f"Total candidates: {len(items)}")


@app.command("download-links")
def download_links_cmd(
    index: int = typer.Argument(..., help="Tab index from list-tabs."),
    out: Path = typer.Option(..., "--out", help="Output directory for downloaded documents."),
) -> None:
    """Download direct http/https document links from a tab using session cookies."""
    saved = cdp.download_links(index, out)
    for path in saved:
        console.print(f"[green]Saved:[/green] {path}")
    console.print(f"Downloaded {len(saved)} file(s).")


@app.command("capture-ireps")
def capture_ireps_cmd(
    index: int = typer.Argument(..., help="IREPS tab index from list-tabs."),
    out: Path = typer.Option(..., "--out", help="Output directory for captured documents."),
) -> None:
    """Read-only capture of IREPS TC Minutes page and onclick-linked PDFs/views."""
    saved = cdp.capture_ireps_tab(index, out)
    for path in saved:
        console.print(f"[green]Captured:[/green] {path}")
    console.print(f"Captured {len(saved)} file(s).")


@app.command("capture-uvam")
def capture_uvam_cmd(
    index: int = typer.Argument(..., help="Authenticated IREPS tab index from list-tabs."),
    out: Path = typer.Option(..., "--out", help="Tender folder containing NIT / tabulation files."),
    item_id: str = typer.Option("", "--item-id", help="Optional UVAM Item ID (auto-detected from NIT/TechTab if omitted)."),
) -> None:
    """Download the live RDSO/UVAM Vendor Directory using an authenticated IREPS CDP session."""
    saved = cdp.capture_uvam_directory(index, out, item_id=item_id)
    for path in saved:
        console.print(f"[green]Captured:[/green] {path}")
    console.print(f"Captured {len(saved)} UVAM file(s).")


@app.command("capture-eoffice")
def capture_eoffice_cmd(
    index: int = typer.Argument(..., help="eOffice tab index from list-tabs."),
    out: Path = typer.Option(..., "--out", help="Output directory for captured documents."),
) -> None:
    """Read-only capture of eOffice test frame text and embedded viewer iframe."""
    saved = cdp.capture_eoffice_tab(index, out)
    for path in saved:
        console.print(f"[green]Captured:[/green] {path}")
    console.print(f"Captured {len(saved)} file(s).")


def _missing_required_files(folder: Path) -> list[str]:
    """Return human-readable list of required tender documents missing or empty in folder."""
    missing: list[str] = []
    for fname in (
        "ireps_fin_tabulation.md",
        "ireps_tech_tabulation.md",
        "01_TC_Minutes_Page.md",
    ):
        p = folder / fname
        if not p.is_file() or p.stat().st_size == 0:
            missing.append(fname)

    if not list(folder.glob("viewNitPdf*.pdf")):
        missing.append("viewNitPdf_*.pdf (NIT PDF)")

    uvam_id = cdp.extract_uvam_item_id(folder) if folder.is_dir() else ""
    if uvam_id:
        uvam_mds = list(folder.glob("uvam_directory_*.md"))
        if not uvam_mds or not any("(ID-" in m.read_text(encoding="utf-8", errors="replace") for m in uvam_mds):
            missing.append(f"uvam_directory_{uvam_id}.md (UVAM Vendor Directory)")

    return missing


@app.command("extract")
def extract_cmd(
    folder: Path = typer.Argument(..., help="Folder containing PDF files to extract."),
) -> None:
    """Extract PDFs in a folder to _extracted/*.md with OCR fallback."""
    outputs = parser.extract_folder(
        folder,
        on_progress=lambda msg: console.print(f"  [dim]{msg}[/dim]", highlight=False),
    )
    for path in outputs:
        console.print(f"[green]Extracted:[/green] {path}")
    summary_path = Path(folder).expanduser().resolve() / "_extracted" / parser.SUMMARY_FILENAME
    if summary_path.is_file():
        import json as _json
        try:
            counts = _json.loads(summary_path.read_text(encoding="utf-8")).get("counts", {})
        except (OSError, _json.JSONDecodeError) as exc:
            logger.warning("Failed to read extraction summary %s: %s", summary_path, exc)
            counts = {}
        console.print(
            f"Extraction summary ({counts.get('extracted', 0)} extracted, "
            f"{counts.get('cached', 0)} cached, "
            f"{counts.get('reused_common_docs', 0)} reused from _common_docs, "
            f"{counts.get('ignored_boilerplate', 0)} boilerplate ignored, "
            f"{counts.get('failed', 0)} failed) -> {summary_path}"
        )
    else:
        console.print(f"Extracted {len(outputs)} file(s).")


@app.command("check")
def check_cmd(
    folder: Path = typer.Argument(..., help="Tender folder to run deterministic Python checks on (no LLM)."),
    allow_incomplete: bool = typer.Option(False, "--allow-incomplete", help="Proceed even if required files are missing."),
) -> None:
    """Run Python-only deterministic checks and output VERIFIED_FACTS.md & .html (for use with any LLM)."""
    root = Path(folder).expanduser().resolve()
    if not allow_incomplete:
        missing = _missing_required_files(root)
        if missing:
            console.print(f"[bold red]Aborted — missing required document(s) in {root}:[/bold red]")
            for m in missing:
                console.print(f"  [red]•[/red] {m}")
            raise typer.Exit(code=1)
    def _emit_progress(msg: str) -> None:
        console.print(f"  [dim]{msg}[/dim]", highlight=False)

    extracted_dir = root / "_extracted"
    non_ignored_pdfs = [
        p for p in root.iterdir()
        if p.is_file() and p.suffix.lower() == ".pdf" and p.name not in parser.IGNORED_BOILERPLATE_PDFS
    ]
    needs_extract = (
        not extracted_dir.is_dir()
        or not any(extracted_dir.glob("*.md"))
        or any(
            not (extracted_dir / f"{p.stem}.md").is_file()
            or (extracted_dir / f"{p.stem}.md").stat().st_mtime < p.stat().st_mtime
            for p in non_ignored_pdfs
        )
    )
    if needs_extract:
        parser.extract_folder(root, on_progress=_emit_progress)
    _emit_progress("Running deterministic verification checks & building VERIFIED_FACTS.md...")
    facts_path = checks.build_verified_facts(root, on_progress=_emit_progress)
    html_path = facts_path.with_suffix(".html")
    html_path.write_text(
        auditor.render_markdown_html(facts_path.read_text(encoding="utf-8"), title=f"{root.name} - Verified Facts"),
        encoding="utf-8",
    )
    console.print(f"[bold green]Verified Facts MD  :[/bold green] {facts_path}")
    console.print(f"[bold green]Verified Facts HTML:[/bold green] {html_path}")
    console.print("[dim]You can upload or paste VERIFIED_FACTS.md into any external LLM (Gemini, ChatGPT, Claude, etc.).[/dim]")


@app.command("case-history")
def case_history_cmd(
    folder: Path = typer.Argument(..., help="Tender folder containing _extracted/eoffice_notings.md."),
    model: str = typer.Option("qwen2.5:7b", "--model", "-m", help="Local Ollama model for History of the Case."),
    force: bool = typer.Option(True, "--force/--no-force", help="Regenerate CASE_HISTORY.md/.html."),
) -> None:
    """Generate standalone CASE_HISTORY.md & .html from eOffice Notings using local Ollama."""
    out_p = auditor.generate_case_history(folder, model=model, force=force)
    if out_p:
        console.print(f"[bold green]Case History MD  :[/bold green] {out_p}")
        console.print(f"[bold green]Case History HTML:[/bold green] {out_p.with_suffix('.html')}")
    else:
        console.print("[yellow]Could not generate Case History (check eoffice_notings.md or Ollama status).[/yellow]")


@app.command("audit")
def audit_cmd(
    folder: Path = typer.Argument(..., help="Folder containing tender PDFs or _extracted/*.md."),
    tc_file: str | None = typer.Option(None, "--tc-file", help="Override TC Minutes filename."),
    model: str = typer.Option("qwen3.5:9b", "--model", help="Ollama model name."),
    think: bool = typer.Option(False, "--think/--no-think", help="Enable Ollama thinking mode."),
    include_all: bool = typer.Option(
        False,
        "--include-all/--no-include-all",
        help="Include large >60k char boilerplate files in the prompt.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Show included/skipped files and prompt size without calling Ollama.",
    ),
    python_only: bool = typer.Option(
        False,
        "--python-only",
        help="Run only deterministic Python checks without calling Ollama (use with any external LLM).",
    ),
) -> None:
    """Run a single-prefill streaming Ollama audit (or --python-only) and write AUDIT_REPORT.md / VERIFIED_FACTS.md."""
    if python_only:
        check_cmd(folder, allow_incomplete=False)
        return
    report_path = auditor.audit_folder(
        folder,
        model=model,
        think=think,
        tc_file=tc_file,
        include_all=include_all,
        dry_run=dry_run,
    )
    if report_path is not None:
        console.print(f"[bold green]Audit report written:[/bold green] {report_path}")
        console.print(f"[bold green]HTML report written:[/bold green] {report_path.with_suffix('.html')}")


def _check_service_status() -> tuple[str, str]:
    """Return human-readable CDP Chrome and Ollama status strings."""
    cdp_status = "[red]Not running (launch 'Chrome (Tender CDP)' from Mint menu)[/red]"
    try:
        r = httpx.get("http://127.0.0.1:9222/json/version", timeout=1.5)
        if r.is_success:
            cdp_status = "[green]Connected (127.0.0.1:9222)[/green]"
    except httpx.HTTPError as exc:
        logger.debug("CDP status probe failed: %s", exc)

    ollama_status = "[red]Not reachable (127.0.0.1:11434)[/red]"
    try:
        r = httpx.get("http://127.0.0.1:11434/api/version", timeout=1.5)
        if r.is_success:
            ver = r.json().get("version", "ok")
            ollama_status = f"[green]Active (v{ver})[/green]"
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("Ollama status probe failed: %s", exc)
    return cdp_status, ollama_status


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _prompt_folder(default_tender: str) -> tuple[str, Path]:
    tender_no = Prompt.ask("Enter Tender No. (folder under ~/tenders/)", default=default_tender).strip()
    folder = Path.home() / "tenders" / tender_no
    return tender_no, folder


@app.command("draft-tcm")
def draft_tcm_cmd(
    folder: Path = typer.Argument(..., help="Tender folder to generate DRAFT_TCM.md & DRAFT_TCM.html for."),
) -> None:
    """Generate an Ideal Streamlined TC Minutes draft from verified source documents."""
    out = draft_tcm.generate_draft_tcm(folder)
    console.print(f"[bold green]Draft TCM MD  :[/bold green] {out}")
    console.print(f"[bold green]Draft TCM HTML:[/bold green] {out.with_suffix('.html')}")


@app.command("learn-tcm")
def learn_tcm_cmd(
    folder: Path = typer.Argument(..., help="Tender folder containing finalized 01_TC_Minutes_Page.md."),
) -> None:
    """Learn precedents, rates, and recurring audit flags from finalized TC Minutes into _common_docs/."""
    kb_file = draft_tcm.learn_from_tcm(folder)
    console.print(f"[bold green]Updated TCM Knowledge Base:[/bold green] {kb_file}")


@app.command("fetch-po")
def fetch_po_cmd(
    po_no: str = typer.Argument("", help="14-digit IREPS PO number (optional when --poview is provided)."),
    ma: str = typer.Option("", "--ma", help="Modification Advice ID (e.g. 005106) to fetch {PO}_{MA}.pdf."),
    poview: str = typer.Option("", "--poview", help="IREPS POVIEW URL or local HTML file to fetch PO and all listed MAs."),
    rly: str = typer.Option("", "--rly", help="Railway zone abbreviation, full name, or 2-digit code (e.g. SR, NER, SCR)."),
    year: int = typer.Option(0, "--year", help="Calendar year (e.g. 2026)."),
    date_str: str = typer.Option("", "--date", help="PO issue date (e.g. 28-JUN-26)."),
    out_dir: str = typer.Option(".", "--out", help="Output cache directory."),
    force: bool = typer.Option(False, "--force", help="Re-download even if cached."),
) -> None:
    """Download an IREPS PO PDF, Modification Advice PDF (--ma), or full POVIEW bundle (--poview)."""
    from tender_audit import ireps_po

    if poview.strip():
        pv = ireps_po.fetch_poview(poview.strip())
        pv_po = pv.get("po_no") or po_no.strip()
        if not pv_po:
            console.print("[red]FAILED[/red] Could not extract PO number from --poview source.")
            raise typer.Exit(code=1)
        pv_year = year or pv.get("year") or None
        pv_rly = rly or pv.get("rly_code") or None
        pv_date = date_str or pv.get("po_date") or None
        po_res = ireps_po.download_po_pdf(
            pv_po,
            cache_dir=out_dir,
            year=pv_year,
            rly_code=pv_rly,
            po_date=pv_date,
            force=force,
        )
        if po_res["status"] in ("downloaded", "cached"):
            console.print(f"[green]{po_res['status'].upper()}[/green] PO {po_res['path']} ({po_res['size_bytes']} bytes) <- {po_res['url']}")
        else:
            console.print(f"[red]FAILED[/red] PO {pv_po}: {po_res['error']}")
            raise typer.Exit(code=1)
        for item in pv.get("mas", []):
            ma_id = item.get("ma_id", "")
            if not ma_id:
                continue
            ma_res = ireps_po.download_ma_pdf(
                pv_po,
                ma_id,
                cache_dir=out_dir,
                year=item.get("year") or pv_year,
                rly_code=item.get("rly_code") or pv_rly,
                po_date=pv_date,
                ma_date=item.get("ma_date"),
                force=force,
            )
            if ma_res["status"] in ("downloaded", "cached"):
                ocr_tag = f" [ocr={ma_res.get('ocr_method', 'none')}]" if ma_res.get("ocr_method") else ""
                console.print(f"[green]{ma_res['status'].upper()}[/green] MA {ma_res['path']} ({ma_res['size_bytes']} bytes){ocr_tag} <- {ma_res['url']}")
            else:
                console.print(f"[yellow]WARN[/yellow] MA {pv_po}_{ma_id}: {ma_res['error']}")
        return

    if not po_no.strip():
        console.print("[red]FAILED[/red] Provide a 14-digit PO_NO or --poview URL/file.")
        raise typer.Exit(code=1)

    if ma.strip():
        res = ireps_po.download_ma_pdf(
            po_no,
            ma.strip(),
            cache_dir=out_dir,
            year=year or None,
            rly_code=rly or None,
            po_date=date_str or None,
            force=force,
        )
        if res["status"] in ("downloaded", "cached"):
            ocr_tag = f" [ocr={res.get('ocr_method', 'none')}]" if res.get("ocr_method") else ""
            console.print(f"[green]{res['status'].upper()}[/green] {res['path']} ({res['size_bytes']} bytes){ocr_tag} <- {res['url']}")
        else:
            console.print(f"[red]FAILED[/red] {res['po_no']}_{res['ma_id']}: {res['error']}")
            raise typer.Exit(code=1)
        return

    res = ireps_po.download_po_pdf(
        po_no,
        cache_dir=out_dir,
        year=year or None,
        rly_code=rly or None,
        po_date=date_str or None,
        force=force,
    )
    if res["status"] in ("downloaded", "cached"):
        console.print(f"[green]{res['status'].upper()}[/green] {res['path']} ({res['size_bytes']} bytes) <- {res['url']}")
    else:
        console.print(f"[red]FAILED[/red] {res['po_no']}: {res['error']}")
        raise typer.Exit(code=1)


@app.command("launch-chrome")
def launch_chrome_cmd(
    port: int = typer.Option(9222, "--port", help="CDP remote debugging port (default: 9222)."),
    open_portals: bool = typer.Option(True, "--open-portals/--no-open-portals", help="Open IREPS and eOffice login tabs."),
) -> None:
    """Launch Chrome in CDP remote debugging mode (Windows / Linux / macOS)."""
    ok, msg = cdp.launch_chrome_cdp(port=port, open_portals=open_portals)
    if ok:
        console.print(f"[bold green]OK:[/bold green] {msg}")
    else:
        console.print(f"[bold red]Failed:[/bold red] {msg}")
        raise typer.Exit(code=1)


@app.command("menu")
def menu_cmd() -> None:
    """Interactive step-by-step guided menu for tender capture, extraction, and auditing."""
    tenders_root = Path.home() / "tenders"
    existing = (
        sorted(
            (p for p in tenders_root.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if tenders_root.is_dir()
        else []
    )
    current_tender = existing[0].name if existing else "TENDER_NO"

    while True:
        cdp_st, ollama_st = _check_service_status()
        console.print(
            Panel.fit(
                f"[bold cyan]Tender Audit Workbench (Read-Only + Local Ollama)[/bold cyan]\n"
                f"CDP Chrome : {cdp_st}\n"
                f"Ollama LLM : {ollama_st}\n"
                f"Active Dir : [yellow]~/tenders/{current_tender}[/yellow]",
                border_style="cyan",
            )
        )
        console.print("[bold]Choose a step:[/bold]")
        console.print("  [cyan]1[/cyan]. Check CDP Chrome & list open IREPS / eOffice tabs")
        console.print("  [cyan]2[/cyan]. Capture IREPS & eOffice tabs (read-only, skips existing PDFs)")
        console.print("  [cyan]3[/cyan]. Extract NIT / Tender PDFs to Markdown (with OCR fallback)")
        console.print("  [cyan]4[/cyan]. Run Python-Only Checks (no LLM -> VERIFIED_FACTS.md/.html for any LLM)")
        console.print("  [cyan]5[/cyan]. Run Full Audit (Python-First + Local Ollama -> AUDIT_REPORT.html)")
        console.print("  [cyan]6[/cyan]. Guided End-to-End (Steps 1 -> 2 -> 3 -> 5)")
        console.print("  [cyan]7[/cyan]. Generate Ideal Draft TC Minutes (-> DRAFT_TCM.html)")
        console.print("  [cyan]8[/cyan]. Learn from Finalized TC Minutes (update _common_docs/tcm_knowledge_base.json)")
        console.print("  [cyan]9[/cyan]. Launch Chrome in CDP Mode (Windows / Linux / macOS)")
        console.print("  [cyan]10[/cyan]. Sync / OCR Policy Circulars (resumable, Ctrl+C safe -> POLICY_CIRCULARS_INDEX.html)")
        console.print("  [cyan]11[/cyan]. Scan New TC Minutes PDF Folder (incremental -> TCM_MINUTES_SCAN.html)")
        console.print("  [cyan]0[/cyan]. Exit\n")

        choice = Prompt.ask("Select option", choices=["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11"], default="5")
        if choice == "0":
            console.print("Goodbye.")
            break

        try:
            if choice in ("1", "6"):
                console.print(f"\n[{_ts()}] [bold]Step 1/4: Checking open CDP Chrome tabs...[/bold]")
                list_tabs_cmd()
                if choice == "1":
                    continue

            if choice in ("2", "6"):
                console.print(f"\n[{_ts()}] [bold]Step 2/4: Verifying IREPS TCM & eOffice Tabs...[/bold]")
                det = cdp.detect_open_tenders()
                detected_tno = det.get("tender_no")
                ireps_idx = det.get("ireps_index")
                eo_idx = det.get("eoffice_index")
                eo_match = det.get("eoffice_matches")

                if not detected_tno or ireps_idx is None:
                    console.print(
                        f"[{_ts()}] [bold red]IREPS TC Minutes page not detected.[/bold red] "
                        "Please open the Tender's TC Minutes Preview Page in Chrome (Tender CDP) and try again."
                    )
                    continue

                eoffice_tab_ok = eo_idx is not None and bool(eo_match)
                console.print(f"  IREPS Tab [{ireps_idx}]   : Tender [bold green]{detected_tno}[/bold green]")
                if eo_idx is None:
                    console.print(
                        f"[{_ts()}] [yellow]eOffice file tab not detected — proceeding without eOffice (eOffice checks will be skipped).[/yellow]"
                    )
                else:
                    console.print(
                        f"  eOffice Tab [{eo_idx}] : Computer No `{det.get('eoffice_comp_no') or '?'}` | "
                        f"Subject: `{det.get('eoffice_subject') or '?'}`"
                    )
                    if not eo_match:
                        console.print(
                            f"[{_ts()}] [yellow]eOffice tab does not match Tender {detected_tno} — skipping eOffice capture/checks.[/yellow]"
                        )
                        eoffice_tab_ok = False

                if eoffice_tab_ok:
                    console.print("  Verification     : [bold green]MATCH (IREPS ↔ eOffice)[/bold green]")
                else:
                    console.print("  Verification     : [bold yellow]IREPS ONLY (eOffice unavailable — checks skipped)[/bold yellow]")
                if not Confirm.ask(f"Evaluate Tender {detected_tno}?", default=True):
                    continue

                current_tender = detected_tno
                folder = Path.home() / "tenders" / current_tender
                capture_ireps_cmd(ireps_idx, folder)
                if eoffice_tab_ok and eo_idx is not None:
                    console.print(f"[{_ts()}] Capturing eOffice Tab [{eo_idx}]...")
                    capture_eoffice_cmd(eo_idx, folder)
                missing = _missing_required_files(folder)
                if missing:
                    console.print(f"[{_ts()}] [bold red]Aborted — required document(s) missing after capture:[/bold red]")
                    for m in missing:
                        console.print(f"  [red]•[/red] {m}")
                    console.print("Please resolve the missing capture(s) and retry before proceeding.")
                    continue
                if choice == "2":
                    continue

            if choice in ("3", "6"):
                console.print(f"\n[{_ts()}] [bold]Step 3/4: Extracting PDFs with OCR fallback (Est. ~2-3 min)...[/bold]")
                if choice == "3":
                    current_tender, folder = _prompt_folder(current_tender)
                else:
                    folder = Path.home() / "tenders" / current_tender
                extract_cmd(folder)
                if choice == "3":
                    continue

            if choice == "4":
                current_tender, folder = _prompt_folder(current_tender)
                check_cmd(folder)
                continue

            if choice in ("5", "6"):
                console.print(f"\n[{_ts()}] [bold]Step 4/4: Running Python-First + Local Ollama Audit (Est. ~4-5 min)...[/bold]")
                if choice == "5":
                    current_tender, folder = _prompt_folder(current_tender)
                else:
                    folder = Path.home() / "tenders" / current_tender
                model = Prompt.ask("Ollama model", default=auditor.DEFAULT_MODEL)
                report_path = auditor.audit_folder(folder, model=model)
                if report_path is not None:
                    html_path = report_path.with_suffix(".html")
                    console.print(f"[{_ts()}] [bold green]Audit report:[/bold green] {report_path}")
                    console.print(f"[{_ts()}] [bold green]HTML report :[/bold green] {html_path}")

            if choice == "7":
                console.print(f"\n[{_ts()}] [bold]Generating Ideal Draft TC Minutes...[/bold]")
                current_tender, folder = _prompt_folder(current_tender)
                out = draft_tcm.generate_draft_tcm(folder)
                console.print(f"[{_ts()}] [bold green]Saved:[/bold green] {out}")
                console.print(f"[{_ts()}] [bold green]HTML :[/bold green] {out.with_suffix('.html')}")

            if choice == "8":
                console.print(f"\n[{_ts()}] [bold]Learning from Finalized TC Minutes...[/bold]")
                current_tender, folder = _prompt_folder(current_tender)
                kb_file = draft_tcm.learn_from_tcm(folder)
                console.print(f"[{_ts()}] [bold green]Updated KB:[/bold green] {kb_file}")

            if choice == "9":
                console.print(f"\n[{_ts()}] [bold]Launching Chrome in CDP Mode...[/bold]")
                ok, msg = cdp.launch_chrome_cdp()
                style = "bold green" if ok else "bold red"
                console.print(f"[{_ts()}] [{style}]{msg}[/{style}]")

            if choice == "10":
                console.print(f"\n[{_ts()}] [bold]Sync / OCR Policy Circulars (press Ctrl+C anytime to pause & resume later)...[/bold]")
                refresh_idx = Confirm.ask("Refresh HTML circular index from SR + RB portals first?", default=True)
                pdf_scope = Prompt.ask("PDF/OCR scope", choices=["none", "debarment", "priority", "all"], default="all")
                sync_circulars_cmd(
                    out=None,
                    years="2020,2021,2022,2023,2024,2025,2026,2027",
                    base_url="http://10.185.80.93/circulars",
                    include_rb=True,
                    fetch_pdfs=(pdf_scope != "none"),
                    scope=("priority" if pdf_scope == "none" else pdf_scope),
                    max_pages=12,
                    force=False,
                    skip_index=(not refresh_idx),
                )

            if choice == "11":
                default_box = Path.home() / "Box" / "Others" / "Office Stuff" / "SWPER" / "Tenders"
                default_dir = str(default_box if default_box.is_dir() else (Path.home() / "tenders"))
                raw_dir = Prompt.ask("TC Minutes PDF folder to scan", default=default_dir)
                md_out, html_out, st = draft_tcm.scan_tcm_minutes_folder(Path(raw_dir))
                console.print(
                    f"[{_ts()}] [bold green]Scanned {st['total']} PDF(s)[/bold green] "
                    f"(new={st['new']}, cached={st['skipped']}, scanned={st['scanned']}, errors={st['errors']})"
                )
                console.print(f"[{_ts()}] [bold green]Saved:[/bold green] {md_out} & {html_out}")
        except Exception as exc:
            logger.exception("Interactive menu error: %s", exc)
            console.print(f"[{_ts()}] [bold red]Error:[/bold red] {exc}")


@app.command("sync-circulars")
def sync_circulars_cmd(
    out: Path | None = typer.Option(None, "--out", help="Directory to save policy_circulars.json (default: ~/tenders/_common_docs)."),
    years: str = typer.Option("2020,2021,2022,2023,2024,2025,2026,2027", "--years", help="Comma-separated SR intranet years to fetch."),
    base_url: str = typer.Option("http://10.185.80.93/circulars", "--base-url", help="SR intranet circulars base URL."),
    include_rb: bool = typer.Option(True, "--rb/--no-rb", help="Also sync public Railway Board apex Procurement Policy Circulars."),
    fetch_pdfs: bool = typer.Option(False, "--fetch-pdfs", help="Download circular PDFs and extract native text / OCR for offline checks."),
    scope: str = typer.Option("priority", "--scope", help="PDF fetch scope: debarment, priority (debarment + active key topics), or all."),
    max_pages: int = typer.Option(12, "--max-pages", help="Maximum pages per PDF to extract/OCR."),
    force: bool = typer.Option(False, "--force", help="Re-download and re-extract already cached circular PDFs."),
    skip_index: bool = typer.Option(False, "--skip-index", help="Skip refreshing HTML index; only fetch/extract PDFs from existing JSON."),
) -> None:
    """Fetch SR intranet & Railway Board apex Policy Circular metadata (and optional PDFs/OCR) offline."""
    from tender_audit.policy_circulars import (
        DEFAULT_RB_BANNING_URL,
        DEFAULT_RB_URL,
        download_and_extract_circular_pdfs,
        sync_policy_circulars,
        write_policy_circulars_index,
    )

    out_dir = out if out is not None else (Path.home() / "tenders" / "_common_docs")
    if not skip_index:
        yr_list = [int(y.strip()) for y in years.split(",") if y.strip().isdigit()]
        payload = sync_policy_circulars(
            out_dir=out_dir,
            years=yr_list,
            base_url=base_url,
            rb_url=DEFAULT_RB_URL if include_rb else None,
            rb_banning_url=DEFAULT_RB_BANNING_URL if include_rb else None,
        )
        console.print(
            f"[bold green]Synced {payload['count']} circular(s)[/bold green] "
            f"(SR years {payload['fetched_years']}, RB={payload['rb_count']}, RB_BAN={payload['rb_banning_count']}) "
            f"-> {out_dir / 'policy_circulars.json'}"
        )
        if payload["failed_years"]:
            console.print(f"[yellow]Failed SR years (offline/unreachable?): {payload['failed_years']}[/yellow]")
        if include_rb and not payload["rb_fetched"]:
            console.print("[yellow]Railway Board public portal unreachable — SR circulars still saved.[/yellow]")
        if include_rb and not payload["rb_banning_fetched"]:
            console.print("[yellow]Railway Board Live Banning Cases portal unreachable.[/yellow]")
    if fetch_pdfs:
        def _progress(i: int, total: int, label: str, status: str) -> None:
            console.print(f"  [{i}/{total}] {label} -> {status}")

        stats = download_and_extract_circular_pdfs(
            out_dir=out_dir,
            scope=scope,
            max_pages=max_pages,
            force=force,
            on_progress=_progress,
        )
        if stats.get("interrupted"):
            console.print("[yellow]Paused by Ctrl+C — progress saved. Rerun to resume from where you left off.[/yellow]")
        console.print(
            f"[bold green]PDFs ({stats['scope']}):[/bold green] "
            f"selected={stats['selected']}, downloaded={stats['downloaded']}, skipped={stats['skipped']}, "
            f"extracted={stats['extracted']} (ocred={stats['ocred']}), "
            f"debarment_parsed={stats['debarment_parsed']}, failed={stats['failed']}"
        )
    if (out_dir / "policy_circulars.json").is_file():
        idx_md, idx_html = write_policy_circulars_index(out_dir)
        console.print(f"[bold green]Circular index written:[/bold green] {idx_md} & {idx_html}")


@app.command("scan-tcm")
def scan_tcm_cmd(
    minutes_dir: Path = typer.Argument(..., help="Folder containing TC Minutes PDFs to scan incrementally."),
    out: Path | None = typer.Option(None, "--out", help="Directory to save TCM_MINUTES_SCAN.md/.html (default: ~/tenders/_common_docs)."),
    max_pages: int = typer.Option(25, "--max-pages", help="Maximum pages per PDF to read."),
) -> None:
    """Incrementally scan a folder of TC Minutes PDFs and summarize topics & cited RB letters."""
    md_out, html_out, st = draft_tcm.scan_tcm_minutes_folder(minutes_dir, out_dir=out, max_pages=max_pages)
    console.print(
        f"[bold green]Scanned {st['total']} PDF(s)[/bold green] "
        f"(new={st['new']}, cached={st['skipped']}, scanned={st['scanned']}, errors={st['errors']})"
    )
    console.print(f"[bold green]Saved:[/bold green] {md_out} & {html_out}")


@app.command("sync-indices")
def sync_indices_cmd(
    out: Path | None = typer.Option(None, "--out", help="Directory to save pvc_indices.json (default: ~/tenders/_common_docs)."),
    import_wpi: Path | None = typer.Option(None, "--import-wpi", help="Import a downloaded DPIIT / data.gov.in WPI CSV file."),
    series: str = typer.Option("2022-23", "--series", help="WPI base-year series label for --import-wpi or API sync (2022-23 or 2011-12)."),
    import_cpi: Path | None = typer.Option(None, "--import-cpi", help="Import a downloaded Labour Bureau All-India CPI-IW CSV file."),
    api_key: str | None = typer.Option(None, "--api-key", help="Personal api.data.gov.in key (or set DATA_GOV_API_KEY env var)."),
) -> None:
    """Cache WPI (2022-23 / 2011-12) and CPI-IW monthly indices offline for PVC verification."""
    from tender_audit.pvc_indices import (
        import_cpi_iw_csv,
        import_wpi_csv,
        sync_wpi_from_data_gov,
    )

    out_dir = out if out is not None else (Path.home() / "tenders" / "_common_docs")
    did_work = False
    if import_wpi is not None:
        st = import_wpi_csv(import_wpi, out_dir=out_dir, series=series)
        console.print(f"[bold green]Imported WPI ({series}):[/bold green] {st['points']} point(s) across {st['keys']} index series")
        did_work = True
    if import_cpi is not None:
        st = import_cpi_iw_csv(import_cpi, out_dir=out_dir)
        console.print(f"[bold green]Imported CPI-IW:[/bold green] {st['points']} point(s)")
        did_work = True
    if api_key is not None or (not did_work):
        try:
            st = sync_wpi_from_data_gov(out_dir=out_dir, api_key=api_key, series=series)
            console.print(
                f"[bold green]Synced WPI ({series}) from api.data.gov.in:[/bold green] "
                f"{st['points']} point(s) across {st['keys']} -> {st['path']}"
            )
        except ValueError as exc:
            console.print(f"[yellow]{exc}[/yellow]")
            console.print("Tip: download CSVs manually and pass [cyan]--import-wpi <file.csv>[/cyan] or [cyan]--import-cpi <file.csv>[/cyan].")
            raise typer.Exit(code=1) from None


@app.callback(invoke_without_command=True)
def main_callback(ctx: typer.Context) -> None:
    """Launch the interactive menu when called without a subcommand."""
    if ctx.invoked_subcommand is None:
        menu_cmd()
