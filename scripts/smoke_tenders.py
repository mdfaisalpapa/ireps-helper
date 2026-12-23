"""Local regression smoke harness for tender folders in ~/tenders.

Usage:
    uv run python scripts/smoke_tenders.py --record [--from-existing]
    uv run python scripts/smoke_tenders.py --check [--from-existing]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

from tender_audit.checks import build_verified_facts

DEFAULT_TENDERS_DIR = Path.home() / "tenders"
DEFAULT_BASELINE = Path(".bridge") / "tender_smoke_baseline.json"


def summarize_verified_facts(md_text: str) -> dict[str, object]:
    """Extract a compact, deterministic structural digest of VERIFIED_FACTS.md."""
    sections: list[str] = []
    verdicts: dict[str, str] = {}
    pass_count = 0
    warn_count = 0
    fail_count = 0

    for raw_line in md_text.splitlines():
        line = raw_line.strip()
        if line.startswith("## "):
            sections.append(re.sub(r"\s+", " ", line))
            continue
        if not line:
            continue
        if "**PASS" in line:
            pass_count += 1
        if "⚠️" in line or "REVIEW" in line:
            warn_count += 1
        if "❌" in line or "FAIL" in line:
            fail_count += 1

        # Capture named check verdicts from both bullet rows and markdown table rows
        m_tbl = re.match(r"^\|\s*\*\*([^*|]+)\*\*\s*\|\s*([^|]+)\|", line)
        m_bul = re.match(r"^-\s*\*\*([^*:]+)\*\*\s*:\s*(.+)$", line)
        match = m_tbl or m_bul
        if match:
            key = re.sub(r"\s+", " ", match.group(1)).strip()
            val = match.group(2).strip()
            if "❌" in val or "FAIL" in val:
                status = "FAIL"
            elif "⚠️" in val or "REVIEW" in val or "MISMATCH" in val:
                status = "WARN"
            elif "PASS" in val:
                status = "PASS"
            else:
                status = "INFO"
            verdicts[key] = status

    bid_ids = sorted(
        set(re.findall(r"\[(\d{7,9})\]", md_text))
        | set(re.findall(r"^\|\s*L\d+\s*\|[^|\n]*\|[^|\n]*\|\s*`(\d{7,9})`\s*\|", md_text, re.M))
    )
    return {
        "section_count": len(sections),
        "sections": sections,
        "unique_bid_id_count": len(bid_ids),
        "pass_lines": pass_count,
        "warn_lines": warn_count,
        "fail_lines": fail_count,
        "verdicts": verdicts,
    }


def discover_tenders(tenders_dir: Path, only: list[str] | None = None) -> list[Path]:
    if not tenders_dir.is_dir():
        raise FileNotFoundError(f"Tenders directory not found: {tenders_dir}")
    selected = set(only or [])
    folders = [
        p
        for p in sorted(tenders_dir.iterdir(), key=lambda x: x.name)
        if p.is_dir() and not p.name.startswith(("_", " ", ".")) and (not selected or p.name in selected)
    ]
    return folders


def collect_snapshot(
    tenders_dir: Path,
    *,
    from_existing: bool,
    only: list[str] | None,
    quiet: bool = False,
) -> dict[str, dict[str, object]]:
    snapshot: dict[str, dict[str, object]] = {}
    folders = discover_tenders(tenders_dir, only)
    total = len(folders)
    t_all = time.monotonic()
    for idx, folder in enumerate(folders, start=1):
        t0 = time.monotonic()
        mode_label = "reading existing" if from_existing else "running checks"
        if not quiet:
            print(f"[{idx}/{total}] {folder.name}: {mode_label}...", flush=True)
        vf_path = folder / "VERIFIED_FACTS.md"
        if not from_existing:
            def _on_progress(msg: str, *, _idx: int = idx, _name: str = folder.name, _t0: float = t0) -> None:
                elapsed = time.monotonic() - _t0
                print(f"  [{_idx}/{total} {_name} +{elapsed:5.1f}s] {msg}", flush=True)

            vf_path = build_verified_facts(folder, on_progress=None if quiet else _on_progress)
        if not vf_path.is_file():
            snapshot[folder.name] = {"missing": True}
            if not quiet:
                print(f"[{idx}/{total}] {folder.name}: MISSING VERIFIED_FACTS.md", flush=True)
            continue
        info = summarize_verified_facts(vf_path.read_text(encoding="utf-8", errors="ignore"))
        snapshot[folder.name] = info
        if not quiet:
            elapsed = time.monotonic() - t0
            print(
                f"[{idx}/{total}] {folder.name}: done in {elapsed:.1f}s "
                f"(sections={info.get('section_count')}, bids={info.get('unique_bid_id_count')}, "
                f"pass={info.get('pass_lines')}, warn={info.get('warn_lines')}, fail={info.get('fail_lines')})",
                flush=True,
            )
    if not quiet and total:
        print(f"Finished {total} tender(s) in {time.monotonic() - t_all:.1f}s.", flush=True)
    return snapshot


def diff_snapshots(
    baseline: dict[str, dict[str, object]],
    current: dict[str, dict[str, object]],
    only: list[str] | None = None,
) -> list[str]:
    diffs: list[str] = []
    if only:
        selected = set(only)
        baseline = {k: v for k, v in baseline.items() if k in selected}
        current = {k: v for k, v in current.items() if k in selected}
    all_keys = sorted(set(baseline) | set(current))
    for tender in all_keys:
        if tender not in baseline:
            diffs.append(f"[{tender}] NEW tender not in baseline")
            continue
        if tender not in current:
            diffs.append(f"[{tender}] MISSING tender from current run")
            continue
        b, c = baseline[tender], current[tender]
        for field in ("section_count", "unique_bid_id_count", "pass_lines", "warn_lines", "fail_lines"):
            if b.get(field) != c.get(field):
                diffs.append(f"[{tender}] {field}: {b.get(field)} -> {c.get(field)}")
        b_v = b.get("verdicts", {}) if isinstance(b.get("verdicts"), dict) else {}
        c_v = c.get("verdicts", {}) if isinstance(c.get("verdicts"), dict) else {}
        for k in sorted(set(b_v) | set(c_v)):
            if b_v.get(k) != c_v.get(k):
                diffs.append(f"[{tender}] verdict '{k}': {b_v.get(k)} -> {c_v.get(k)}")
    return diffs


def main() -> int:
    ap = argparse.ArgumentParser(description="Local regression smoke harness for ~/tenders.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true", help="Record baseline JSON snapshot.")
    mode.add_argument("--check", action="store_true", help="Compare current output against baseline.")
    ap.add_argument("--tenders-dir", type=Path, default=DEFAULT_TENDERS_DIR)
    ap.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    ap.add_argument("--from-existing", action="store_true", help="Read existing VERIFIED_FACTS.md without re-running checks.")
    ap.add_argument("--tender", action="append", help="Restrict to specific tender folder name(s).")
    ap.add_argument("-q", "--quiet", action="store_true", help="Suppress live per-step progress output.")
    args = ap.parse_args()

    current = collect_snapshot(args.tenders_dir, from_existing=args.from_existing, only=args.tender, quiet=args.quiet)
    if args.record:
        args.baseline.parent.mkdir(parents=True, exist_ok=True)
        merged = current
        if args.tender and args.baseline.is_file():
            existing = json.loads(args.baseline.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                merged = {**existing, **current}
        args.baseline.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"Recorded baseline for {len(current)} tender(s) -> {args.baseline}")
        for name, info in current.items():
            print(
                f"  {name}: sections={info.get('section_count')}, "
                f"bids={info.get('unique_bid_id_count')}, "
                f"pass={info.get('pass_lines')}, warn={info.get('warn_lines')}, fail={info.get('fail_lines')}"
            )
        return 0

    if not args.baseline.is_file():
        print(f"Baseline not found: {args.baseline}. Run with --record first.", file=sys.stderr)
        return 2
    baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
    diffs = diff_snapshots(baseline, current, only=args.tender)
    if diffs:
        print(f"Detected {len(diffs)} regression diff(s):")
        for d in diffs:
            print(f"  - {d}")
        return 1
    print(f"OK — {len(current)} tender(s) match baseline ({args.baseline})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
