"""Tests for per-tender logging utilities and narrowed exception warnings."""

from __future__ import annotations

import logging
from pathlib import Path

from tender_audit.draft_tcm import _load_kb
from tender_audit.logging_utils import attach_tender_log, get_logger
from tender_audit.parser import _resolve_common_canonical_pdf


def test_attach_tender_log_writes_and_detaches(tmp_path: Path) -> None:
    log_file = tmp_path / "tender_audit.log"
    logger = get_logger("tender_audit.test_module")

    with attach_tender_log(tmp_path) as yielded_path:
        assert yielded_path == log_file.resolve()
        logger.debug("debug ignored")
        logger.info("info ignored")
        logger.warning("warn recorded")

    pkg_logger = logging.getLogger("tender_audit")
    assert not any(isinstance(h, logging.FileHandler) for h in pkg_logger.handlers)

    text = log_file.read_text(encoding="utf-8")
    assert "WARNING [tender_audit.test_module] warn recorded" in text
    assert "debug ignored" not in text
    assert "info ignored" not in text


def test_attach_tender_log_no_duplicate_lines_nested_or_repeated(tmp_path: Path) -> None:
    log_file = tmp_path / "tender_audit.log"
    logger = get_logger("tender_audit.test_nested")

    with attach_tender_log(tmp_path):
        with attach_tender_log(tmp_path):
            logger.warning("nested once")

    with attach_tender_log(tmp_path):
        logger.warning("repeated once")

    lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    assert "nested once" in lines[0]
    assert "repeated once" in lines[1]


def test_corrupt_manifest_and_kb_emit_warnings(tmp_path: Path, monkeypatch) -> None:
    common_dir = tmp_path / "_common_docs"
    common_dir.mkdir(parents=True, exist_ok=True)
    (common_dir / "manifest.json").write_text("{corrupt json", encoding="utf-8")
    kb_file = common_dir / "tcm_knowledge_base.json"
    kb_file.write_text("{corrupt kb", encoding="utf-8")
    monkeypatch.setattr("tender_audit.draft_tcm._kb_path", lambda _root: kb_file)

    with attach_tender_log(tmp_path):
        assert _resolve_common_canonical_pdf(tmp_path / "sample.pdf", common_dir) is None
        kb = _load_kb(tmp_path)
        assert kb == {"version": 1, "tenders": {}, "lessons_learned": []}

    text = (tmp_path / "tender_audit.log").read_text(encoding="utf-8")
    assert "Failed to read common manifest" in text
    assert "Failed to load TCM knowledge base" in text
