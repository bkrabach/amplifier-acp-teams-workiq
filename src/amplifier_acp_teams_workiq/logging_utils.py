"""Bounded rotating file logging and repeated-error deduplication helpers."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that keeps newly created and rotated log files 0600 on POSIX."""

    def _open(self):  # type: ignore[override]
        stream = super()._open()
        if os.name == "posix":
            try:
                os.chmod(self.baseFilename, 0o600)
            except OSError:
                pass
        return stream


def configure_logging(
    *,
    verbose: bool = False,
    log_file: str | Path | None = None,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
    include_stderr: bool = True,
    logger_name: str | None = None,
) -> logging.Logger:
    """Configure console and optional bounded rotating file logging.

    Safe to call multiple times: replaces handlers managed by this helper without
    leaking file descriptors or duplicating log lines.
    """
    level = logging.DEBUG if verbose else logging.INFO
    target = logging.getLogger(logger_name)
    target.setLevel(level)

    # Remove previously attached handlers created by configure_logging.
    for existing in list(target.handlers):
        if getattr(existing, "_teams_workiq_managed", False):
            target.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATEFMT)

    if include_stderr:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        stream_handler._teams_workiq_managed = True  # type: ignore[attr-defined]
        target.addHandler(stream_handler)

    if log_file is not None:
        path = Path(log_file).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(path.parent, 0o700)
            except OSError:
                pass
        file_handler = _PrivateRotatingFileHandler(
            path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        file_handler._teams_workiq_managed = True  # type: ignore[attr-defined]
        target.addHandler(file_handler)

    return target


@dataclass(slots=True)
class ErrorDecision:
    """Action returned by ErrorDeduplicator for an observed error."""

    action: str  # "emit_full" | "emit_summary" | "suppress"
    key: tuple[str, str]
    total_count: int
    suppressed_count: int
    elapsed_seconds: float = 0.0
    previous_summary: str | None = None


class ErrorDeduplicator:
    """Suppress identical consecutive errors and emit bounded periodic summaries.

    - First occurrence of an error key -> ``emit_full`` (caller logs full details/traceback).
    - Identical repeats within ``summary_interval_seconds`` -> ``suppress``.
    - Once ``summary_interval_seconds`` has elapsed -> ``emit_summary`` with suppressed count.
    - On recovery (``record_success``) or switch to a different error key, returns a
      concise summary of any suppressed occurrences so counts are never silently lost.
    """

    def __init__(
        self,
        *,
        summary_interval_seconds: float = 300.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.summary_interval_seconds = max(0.0, float(summary_interval_seconds))
        self._clock = clock or time.monotonic
        self._current_key: tuple[str, str] | None = None
        self._first_seen_at: float = 0.0
        self._last_emitted_at: float = 0.0
        self._total_count: int = 0
        self._suppressed_since_emit: int = 0

    @staticmethod
    def make_key(exc: BaseException) -> tuple[str, str]:
        msg = " ".join(str(exc).split())[:240]
        return (type(exc).__name__, msg)

    def _format_summary(self, *, prefix: str) -> str:
        assert self._current_key is not None
        exc_type, msg = self._current_key
        elapsed = max(0.0, self._clock() - self._last_emitted_at)
        detail = f"{exc_type}: {msg}" if msg else exc_type
        return (
            f"{prefix} (suppressed {self._suppressed_since_emit}x in last {elapsed:.0f}s, "
            f"total {self._total_count}x): {detail}"
        )

    def record_error(self, exc: BaseException) -> ErrorDecision:
        now = self._clock()
        key = self.make_key(exc)

        if self._current_key != key:
            previous_summary: str | None = None
            if self._current_key is not None and self._suppressed_since_emit > 0:
                previous_summary = self._format_summary(prefix="Previous repeated error ended")
            self._current_key = key
            self._first_seen_at = now
            self._last_emitted_at = now
            self._total_count = 1
            self._suppressed_since_emit = 0
            return ErrorDecision(
                action="emit_full",
                key=key,
                total_count=1,
                suppressed_count=0,
                previous_summary=previous_summary,
            )

        self._total_count += 1
        self._suppressed_since_emit += 1
        elapsed = now - self._last_emitted_at
        if elapsed >= self.summary_interval_seconds:
            suppressed = self._suppressed_since_emit
            self._suppressed_since_emit = 0
            self._last_emitted_at = now
            return ErrorDecision(
                action="emit_summary",
                key=key,
                total_count=self._total_count,
                suppressed_count=suppressed,
                elapsed_seconds=elapsed,
            )

        return ErrorDecision(
            action="suppress",
            key=key,
            total_count=self._total_count,
            suppressed_count=self._suppressed_since_emit,
            elapsed_seconds=elapsed,
        )

    def record_success(self) -> str | None:
        """Clear error state on recovery and return a summary if errors were suppressed."""
        if self._current_key is None:
            return None
        summary: str | None = None
        if self._suppressed_since_emit > 0:
            summary = self._format_summary(prefix="Poll recovered after repeated error")
        self._current_key = None
        self._first_seen_at = 0.0
        self._last_emitted_at = 0.0
        self._total_count = 0
        self._suppressed_since_emit = 0
        return summary
