"""
Logging for remote troubleshooting.

Three places, so problems can be traced after the fact:
- stdout -> the systemd journal (RAM only on the box, so lost on a power cut);
- a small rotating file in /var/log/sonspotplay that survives reboots (INFO and up,
  a few lines a minute at most, so the eMMC barely notices);
- an in-memory buffer of recent events, served in /diagnostics.txt.

Secrets are never logged: the Soloist API key is not in the config and nothing here
reads it.
"""

from __future__ import annotations

import logging
import logging.handlers
import time
from collections import deque
from pathlib import Path

JOURNAL_FORMAT = "%(levelname)s %(name)s: %(message)s"
FILE_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
FILE_MAX_BYTES = 1_000_000
FILE_BACKUPS = 4

LOG = logging.getLogger(__name__)


class RecentEvents(logging.Handler):
    """Keeps the last ``capacity`` records as text lines."""

    def __init__(self, capacity: int = 400) -> None:
        super().__init__(logging.INFO)
        self.lines: deque[str] = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
            text = f"{stamp} {record.levelname} {record.name}: {record.getMessage()}"
            if record.exc_info and record.exc_info[1] is not None:
                err = record.exc_info[1]
                text += f" [{type(err).__name__}: {err}]"
            self.lines.append(text)
        except Exception:  # pragma: no cover - logging must never raise
            self.handleError(record)


RECENT = RecentEvents()


def setup_logging(level: str = "INFO", log_file: str = "") -> None:
    """Journal at ``level``; file and recent-events buffer at INFO or above."""
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(format=JOURNAL_FORMAT)
    journal_level = logging.getLevelName(level.upper())
    if not isinstance(journal_level, int):
        journal_level = logging.INFO
    for handler in root.handlers:
        if not isinstance(handler, (RecentEvents, logging.handlers.RotatingFileHandler)):
            handler.setLevel(journal_level)
    root.setLevel(min(journal_level, logging.INFO))
    if RECENT not in root.handlers:
        root.addHandler(RECENT)
    # aiohttp's own access log and chatter are not useful here
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    if log_file and not any(
        isinstance(h, logging.handlers.RotatingFileHandler) for h in root.handlers
    ):
        try:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            handler = logging.handlers.RotatingFileHandler(
                log_file, maxBytes=FILE_MAX_BYTES, backupCount=FILE_BACKUPS, encoding="utf-8"
            )
        except OSError as err:
            LOG.warning("Cannot write log file %s (%s); journal only", log_file, err)
            return
        handler.setLevel(max(journal_level, logging.INFO))
        handler.setFormatter(logging.Formatter(FILE_FORMAT))
        root.addHandler(handler)


def duration(seconds: float) -> str:
    """3725 -> '1h02m', 75 -> '1m15s', 4.2 -> '4.2s'."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h{minutes:02d}m"
    return f"{hours // 24}d{hours % 24:02d}h"
