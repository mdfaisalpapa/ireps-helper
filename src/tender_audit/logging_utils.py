"""Structured logging utilities for tender-audit."""

from __future__ import annotations

from contextlib import contextmanager
import logging
from pathlib import Path
from collections.abc import Iterator

_PACKAGE_LOGGER_NAME = "tender_audit"
_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


def get_logger(name: str) -> logging.Logger:
    """Return a module logger under the tender_audit hierarchy."""
    return logging.getLogger(name)


@contextmanager
def attach_tender_log(folder: Path) -> Iterator[Path]:
    """Attach a WARNING+ FileHandler writing to <folder>/tender_audit.log.

    Nested calls for the same log file reuse the existing handler without
    duplicating log lines, and the handler is detached and closed on exit.
    """
    log_dir = Path(folder)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = (log_dir / "tender_audit.log").resolve()

    pkg_logger = logging.getLogger(_PACKAGE_LOGGER_NAME)
    for existing in pkg_logger.handlers:
        if isinstance(existing, logging.FileHandler) and Path(existing.baseFilename).resolve() == log_path:
            yield log_path
            return

    handler = logging.FileHandler(log_path, encoding="utf-8")
    handler.setLevel(logging.WARNING)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))

    prev_level = pkg_logger.level
    prev_propagate = pkg_logger.propagate
    if pkg_logger.level == logging.NOTSET or pkg_logger.level > logging.WARNING:
        pkg_logger.setLevel(logging.WARNING)
    pkg_logger.propagate = False
    pkg_logger.addHandler(handler)
    try:
        yield log_path
    finally:
        pkg_logger.removeHandler(handler)
        handler.close()
        pkg_logger.setLevel(prev_level)
        pkg_logger.propagate = prev_propagate
