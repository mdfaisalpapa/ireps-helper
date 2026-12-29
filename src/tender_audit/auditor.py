"""Python-first + compact CPU-mode Ollama tender auditor."""

from __future__ import annotations

import html
import json
import re
from datetime import datetime
from pathlib import Path

import httpx
from markdown_it import MarkdownIt

from tender_audit.checks import build_verified_facts
from tender_audit.logging_utils import get_logger
from tender_audit.parser import extract_folder

logger = get_logger(__name__)


def _ts() -> str:
    return datetime.now().strftime("%H:%M:%S")

OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3.5:9b"
NUM_CTX = 16384
NUM_PREDICT = 900


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{title}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 100%; margin: 1rem 0; padding: 0 1.25rem; box-sizing: border-box; line-height: 1.5; color: #1f2937; }}
  h1, h2, h3, h4 {{ color: #111827; margin-top: 1.5rem; }}
  h1 {{ border-bottom: 2px solid #2563eb; padding-bottom: 0.4rem; }}
  h2 {{ border-bottom: 1px solid #e5e7eb; padding-bottom: 0.25rem; }}
  table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: 0.88rem; }}
  th, td {{ border: 1px solid #d1d5db; padding: 0.42rem 0.55rem; text-align: left; vertical-align: top; }}
  th {{ background: #f3f4f6; font-weight: 600; }}
  tr:nth-child(even) {{ background: #f9fafb; }}
  tr.row-top3 {{ background-color: #dcfce7 !important; }}
  tr.row-dev-qual {{ background-color: #dbeafe !important; }}
  tr.row-mse-pref {{ background-color: #fef9c3 !important; }}
  code {{ background: #f3f4f6; padding: 0.1rem 0.35rem; border-radius: 4px; font-size: 0.88rem; }}
  hr {{ border: none; border-top: 1px solid #d1d5db; margin: 1.5rem 0; }}
  @media print {{ body {{ max-width: 100%; margin: 0.5in; }} }}
</style>
</head>
<body>
{body}
<script>
document.addEventListener('click', function (e) {{
  var a = e.target.closest('a[href]');
  if (!a) return;
  var href = a.getAttribute('href') || '';
  if (!href || href.charAt(0) === '#') return;
  e.preventDefault();
  window.open(
    a.href,
    '_blank',
    'width=1150,height=820,left=80,top=40,menubar=no,toolbar=no,location=yes,resizable=yes,scrollbars=yes'
  );
}});
</script>
</body>
</html>
"""


def generate_case_history(
    folder_path: str | Path,
    model: str = "qwen2.5:7b",
    ollama_url: str = OLLAMA_URL,
    force: bool = False,
) -> Path | None:
    """Generate a grounded LLM 'History of the Case' from eOffice Notings & cache it."""
    root = Path(folder_path).expanduser().resolve()
    notings_md = root / "_extracted" / "eoffice_notings.md"
    if not notings_md.is_file():
        return None
    cache_path = root / "CASE_HISTORY.md"
    src_stat = notings_md.stat()
    sig = f"<!-- src_mtime={int(src_stat.st_mtime)} src_size={src_stat.st_size} -->"
    if not force and cache_path.is_file():
        existing = cache_path.read_text(encoding="utf-8", errors="replace")
        if existing.startswith(sig) and len(existing) > len(sig) + 40:
            return cache_path

    raw = notings_md.read_text(encoding="utf-8", errors="replace")
    cur_pg = 1
    cur_num: int | None = None
    cur_pg_num = 1
    cur_lines: list[str] = []
    cur_meta = ""
    notes: list[tuple[int, int, str, str]] = []

    def _flush() -> None:
        nonlocal cur_meta
        if cur_num is None:
            return
        body = re.sub(r"<[^>]+>|\*+", "", " ".join(cur_lines))
        body = re.sub(r"Generated from eOffice by[^\n]+", "", body, flags=re.I)
        body = re.sub(r"\s+", " ", body).strip()
        if body:
            notes.append((cur_num, cur_pg_num, cur_meta, body[:220]))
        cur_meta = ""

    for ln in raw.splitlines():
        m_pg = re.match(r"^<!--\s*Page\s+(\d+)\s*-->$", ln.strip())
        if m_pg:
            cur_pg = int(m_pg.group(1))
            continue
        m_note = re.match(
            r"^#{0,3}\s*\*{0,2}(?:\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M\s+)?Note\s+(?:No\.?\s*)?#?(\d+)\*{0,2}(.*)$",
            ln.strip(),
            re.I,
        )
        if m_note:
            note_rest = m_note.group(2).strip()
            # Ignore repeated attachment page headers like "Note No. #14 Attachment: ..."
            if re.match(r"^Attachment\s*:", note_rest, re.I):
                continue
            cand_num = int(m_note.group(1))
            if cur_num == cand_num and cur_pg != cur_pg_num and not re.sub(r"[\s*_#]+", "", note_rest):
                continue
            _flush()
            cur_num = cand_num
            cur_pg_num = cur_pg
            cur_lines = [note_rest] if note_rest else []
            m_dt = re.search(r"(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M)", ln)
            if m_dt:
                cur_meta = m_dt.group(1)
            continue
        m_meta = re.match(r"^\*{0,2}(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M(?:\s+[^*\n]+)?)\*{0,2}$", ln.strip())
        if m_meta and cur_num is not None:
            cur_meta = m_meta.group(1).strip()
            continue
        if cur_num is not None and ln.strip():
            cur_lines.append(ln.strip())
    _flush()
    if not notes:
        return None

    digest_lines = [
        f"- Note #{n} (p.{pg}" + (f", {meta}" if meta else "") + f"): {txt}"
        for n, pg, meta, txt in notes
    ]
    digest = "\n".join(digest_lines)
    if len(digest) > 8000:
        # Keep first 18 + last 20 notes if long so CPU prefill stays fast, explicitly noting the omission
        omitted = max(0, len(digest_lines) - 38)
        omission_marker = f"... ({omitted} intermediate note(s) omitted for context budget) ..." if omitted else "..."
        digest = "\n".join(digest_lines[:18] + [omission_marker] + digest_lines[-20:])

    prompt = (
        "Based ONLY on the eOffice Notings digest below, write a concise chronological "
        "'History of the Case' (6 to 10 bullet points, max 240 words) covering: "
        "(1) Indent/AAC initiation & Finance vetting, (2) Purchase Proposal & Class-I/RDSO approvals, "
        "(3) Tender floating/opening, and (4) Technical scrutiny / post-opening actions.\n"
        "Every bullet MUST cite exact markdown links `[Note #N (p.P)](eoffice_notings.pdf#page=P)` "
        "and only facts/dates/values explicitly present above. Do NOT invent any Note number, date, or figure.\n\n"
        f"{digest}\n"
    )
    payload: dict[str, object] = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You summarize Indian Railways eOffice notings strictly from provided text."},
            {"role": "user", "content": prompt},
        ],
        "stream": False,
        "options": {"num_ctx": 4096, "num_predict": 380, "num_gpu": 0},
    }
    if "qwen3" in model.lower():
        payload["think"] = False

    try:
        with httpx.Client(timeout=300.0) as client:
            resp = client.post(f"{ollama_url}/api/chat", json=payload)
            if resp.status_code == 404 and model != DEFAULT_MODEL:
                payload["model"] = DEFAULT_MODEL
                if "qwen3" in DEFAULT_MODEL.lower():
                    payload["think"] = False
                else:
                    payload.pop("think", None)
                resp = client.post(f"{ollama_url}/api/chat", json=payload)
            resp.raise_for_status()
            content = ((resp.json().get("message") or {}).get("content") or "").strip()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Case History Ollama error: %s", exc)
        if force:
            print(f"[warn] Case History Ollama error: {exc}", flush=True)
        return None

    if not content:
        return None
    md_out = f"{sig}\n# History of the Case ({root.name})\n\n{content}\n"
    cache_path.write_text(md_out, encoding="utf-8")
    cache_path.with_suffix(".html").write_text(
        render_markdown_html(md_out, title=f"{root.name} - History of the Case"),
        encoding="utf-8",
    )
    return cache_path


def _collapse_table_row_subbullets(md_text: str) -> str:
    """Collapse multi-line sub-bullet sequences inside pipe table rows into <br>• lines."""
    out_lines: list[str] = []
    open_row: str | None = None
    for ln in md_text.splitlines():
        stripped = ln.strip()
        if open_row is not None:
            if re.match(r"^\s+(?:[-*+•]\s+)?", ln) and not stripped.startswith("|"):
                sub_txt = re.sub(r"^\s*(?:[-*+•]\s*)+", "", ln).strip()
                if sub_txt:
                    open_row = f"{open_row}<br>• {sub_txt}"
                continue
            out_lines.append(open_row)
            open_row = None
        if stripped.startswith("|"):
            if stripped.endswith("|"):
                out_lines.append(ln)
            else:
                open_row = ln
            continue
        out_lines.append(ln)
    if open_row is not None:
        out_lines.append(open_row)
    return "\n".join(out_lines)


def render_markdown_html(md_text: str, title: str = "Tender Audit Report") -> str:
    """Render Markdown (with GFM tables) into a standalone print-friendly HTML page."""
    md_text = _collapse_table_row_subbullets(md_text)
    md = MarkdownIt("commonmark").enable("table")
    _orig_validate = md.validateLink
    md.validateLink = lambda url: url.startswith("file://") or _orig_validate(url)
    rendered = md.render(md_text)
    rendered = re.sub(r'<a\s+href="([^"]+)">', r'<a href="\1" target="_blank" rel="noopener noreferrer">', rendered)
    rendered = re.sub(r"<tr>(?=(?:(?!</tr>).)*\[Top-3\])", '<tr class="row-top3">', rendered, flags=re.S)
    rendered = re.sub(r"<tr>(?=(?:(?!</tr>).)*\[Dev-Qual\])", '<tr class="row-dev-qual">', rendered, flags=re.S)
    rendered = re.sub(r"<tr>(?=(?:(?!</tr>).)*\[MSE-Pref\])", '<tr class="row-mse-pref">', rendered, flags=re.S)
    return _HTML_TEMPLATE.format(title=html.escape(title), body=rendered)


def render_tcm_anchored_html(tc_text: str, title: str = "TC Minutes") -> str:
    """Render TC Minutes text/markdown into styled HTML with section/clause anchors."""
    lines_out: list[str] = []
    seen_anchors: set[str] = set()
    for raw_ln in tc_text.splitlines():
        s = raw_ln.strip()
        if not s:
            lines_out.append("")
            continue
        anchor_id = ""
        m_sec = re.match(r"^(?:Section\s*)?(\d+\.\d+)\b(.*)$", s, re.I)
        m_note = re.match(r"^Note\s*#?(\d+)\b(.*)$", s, re.I)
        if m_sec:
            cand = "tcm-sec-" + re.sub(r"[^a-z0-9]+", "-", m_sec.group(1).lower()).strip("-")
            if cand not in seen_anchors:
                seen_anchors.add(cand)
                anchor_id = cand
                s = f"### <span id=\"{anchor_id}\"></span>Section {m_sec.group(1)}{m_sec.group(2)}"
        elif m_note:
            cand = f"tcm-note-{m_note.group(1)}"
            if cand not in seen_anchors:
                seen_anchors.add(cand)
                anchor_id = cand
                s = f"#### <span id=\"{anchor_id}\"></span>Note #{m_note.group(1)}{m_note.group(2)}"
        lines_out.append(s)
    return render_markdown_html("\n".join(lines_out), title=title)


def _build_eval_prompt(facts_text: str) -> str:
    clean_facts = re.sub(r"<!--.*?-->", "", facts_text, flags=re.S).strip()
    return (
        "<verified_facts>\n"
        f"{clean_facts}\n"
        "</verified_facts>\n\n"
        "You are advising the Finance Member of an Indian Railways Tender Committee.\n"
        "Based ONLY on <verified_facts> above, write a concise, actionable final audit assessment (max 450 words).\n"
        "Do NOT repeat the full bidder price table or eOffice correspondence list (they are appended below).\n"
        "Note: 'Approved' vendors are eligible for Bulk orders; 'Developmental' vendors are eligible for Developmental orders only.\n"
        "1. **Eligibility & Compliance Summary** (Approved vs Developmental, Local Content/UDIN, MSE).\n"
        "2. **Financial & Arithmetic Verification** (Qty sum, financial tabulation & arithmetic check, L1–L4 summary, LPR %).\n"
        "3. **Red Flags & Discrepancies** (Inspection clause contradiction, Estimate value note, missing items).\n"
        "4. **Recommendation on Signing TCM** (Clear Yes / Yes with remarks / Return, with exact points to note).\n"
        "Respond strictly in English. Quote exact figures and BidIds from <verified_facts>."
    )


def audit_folder(
    folder_path: str | Path,
    model: str = DEFAULT_MODEL,
    think: bool = False,
    tc_file: str | None = None,
    include_all: bool = False,
    dry_run: bool = False,
    ollama_url: str = OLLAMA_URL,
) -> Path | None:
    """Run deterministic Python checks into VERIFIED_FACTS.md, then 1 compact Ollama eval pass."""
    root = Path(folder_path).expanduser().resolve()
    extracted_dir = root / "_extracted"
    if not extracted_dir.is_dir() or not any(extracted_dir.glob("*.md")):
        extract_folder(root)

    print(f"[{_ts()}] [1/3] Running deterministic Python checks...", flush=True)
    facts_path = build_verified_facts(root)
    facts_text = facts_path.read_text(encoding="utf-8")
    prompt = _build_eval_prompt(facts_text)
    est_tok = max(1, len(prompt) // 3)
    req_ctx = min(32768, max(NUM_CTX, est_tok + NUM_PREDICT + 1024))
    est_prefill_s = max(15, int(est_tok / 25))
    est_gen_s = 160
    est_total_s = est_prefill_s + est_gen_s

    if dry_run:
        print(f"Dry-Run Summary for: {root}")
        print(f"Verified Facts: {facts_path} ({len(facts_text):,} chars)")
        print(f"Model: {model} | think={think} | num_ctx={req_ctx} | num_gpu=0 (CPU)")
        print(f"Prompt size: {len(prompt):,} chars (~{est_tok:,} est. tokens)")
        print(f"Est. pass time: ~{est_total_s // 60}m {est_total_s % 60:02d}s")
        return None

    print(
        f"[{_ts()}] [2/3] Sending VERIFIED_FACTS.md ({len(prompt):,} chars, ~{est_tok:,} est. tokens) "
        f"to Ollama ({model}, num_ctx={req_ctx}, CPU num_gpu=0) | Est. this pass: ~{est_total_s // 60}m {est_total_s % 60:02d}s "
        f"(prefill ~{est_prefill_s}s + gen ~{est_gen_s}s) | Total est.: ~{est_total_s // 60}m {est_total_s % 60:02d}s",
        flush=True,
    )
    payload: dict[str, object] = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are an Indian Railways Finance Member tender audit advisor. "
                    "Respond strictly in English using only the verified facts provided."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        "stream": True,
        "options": {
            "num_ctx": req_ctx,
            "num_predict": NUM_PREDICT,
            "num_gpu": 0,
        },
    }
    if "qwen3" in model.lower() or think:
        payload["think"] = think

    chunks: list[str] = []
    final_metrics: dict[str, int] = {}
    first_token = True
    with httpx.stream("POST", f"{ollama_url}/api/chat", json=payload, timeout=600.0) as resp:
        if resp.is_error:
            err_body = resp.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Ollama HTTP {resp.status_code}: {err_body}")
        for line in resp.iter_lines():
            if not line:
                continue
            data = json.loads(line)
            if data.get("error"):
                raise RuntimeError(f"Ollama error: {data['error']}")
            token = (data.get("message") or {}).get("content", "") or data.get("response", "")
            if token:
                if first_token:
                    print(f"\n[{_ts()}] [3/3] Streaming final evaluation:\n", flush=True)
                    first_token = False
                print(token, end="", flush=True)
                chunks.append(token)
            if data.get("done"):
                final_metrics = data
                break
    print("", flush=True)

    if not chunks:
        raise RuntimeError("Ollama stream ended with 0 tokens (check `journalctl -u ollama`).")

    pec = final_metrics.get("prompt_eval_count", 0)
    ped = final_metrics.get("prompt_eval_duration", 0)
    ec = final_metrics.get("eval_count", 0)
    ed = final_metrics.get("eval_duration", 0)
    prefill_tps = f"{pec / (ped / 1e9):.2f}" if ped else "N/A"
    eval_tps = f"{ec / (ed / 1e9):.2f}" if ed else "N/A"
    print(
        f"\n[{_ts()}] [metrics] prefill: {pec} tok @ {prefill_tps} tok/s | eval: {ec} tok @ {eval_tps} tok/s",
        flush=True,
    )

    report_lines = [
            "# Tender Audit Report (Python-First + Local Ollama)",
            "",
            f"- **Folder**: `{root}`",
            f"- **Model**: `{model}` (`num_ctx={req_ctx}`, `num_gpu=0` CPU)",
            f"- **Speed Metrics**: prefill `{pec}` tok @ `{prefill_tps} tok/s`, eval `{ec}` tok @ `{eval_tps} tok/s`",
            "",
            "## Executive Audit Assessment (LLM)",
            "",
            "".join(chunks).strip(),
            "",
            "---",
            "",
            facts_text.strip(),
            "",
        ]
    report_text = "\n".join(report_lines)
    report_path = root / "AUDIT_REPORT.md"
    report_path.write_text(report_text, encoding="utf-8")
    html_path = root / "AUDIT_REPORT.html"
    html_path.write_text(render_markdown_html(report_text, title=f"Tender Audit Report - {root.name}"), encoding="utf-8")
    return report_path
