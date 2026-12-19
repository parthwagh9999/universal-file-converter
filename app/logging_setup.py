"""Privacy-preserving structured logging setup for the Universal File Converter."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path


_SENSITIVE_QUERY_RE = re.compile(r"(password|token|secret|key)\s*=\s*\S+", re.IGNORECASE)


class PrivacySanitizingFilter(logging.Filter):
    """Redact potential credentials or secrets from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _SENSITIVE_QUERY_RE.sub(r"\1=[REDACTED]", record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: ("[REDACTED]" if "password" in str(k).lower() else v)
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                cleaned = []
                for arg in record.args:
                    if isinstance(arg, str):
                        cleaned.append(_SENSITIVE_QUERY_RE.sub(r"\1=[REDACTED]", arg))
                    else:
                        cleaned.append(arg)
                record.args = tuple(cleaned)
        return True


def close_logging_handlers() -> None:
    """Flush and close all handlers attached to the `ufc` logger (helpful on Windows cleanup)."""
    root = logging.getLogger("ufc")
    for handler in list(root.handlers):
        try:
            handler.flush()
            handler.close()
        except Exception:
            pass
        root.removeHandler(handler)


def setup_logging(
    logs_dir: Path | None = None,
    level: int = logging.INFO,
    console: bool = False,
) -> logging.Logger:
    """Configure root application logger with rotating file output and privacy filtering."""
    root = logging.getLogger("ufc")
    root.setLevel(level)

    # Avoid duplicate handlers on repeated calls
    if root.handlers:
        return root

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    privacy_filter = PrivacySanitizingFilter()

    if logs_dir is not None:
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_file = logs_dir / "converter.log"
        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(privacy_filter)
        root.addHandler(file_handler)

    if console or logs_dir is None:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(privacy_filter)
        root.addHandler(stream_handler)

    return root
