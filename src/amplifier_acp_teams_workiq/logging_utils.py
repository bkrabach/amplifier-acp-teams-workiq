"""Bounded rotating file logging and repeated-error deduplication helpers."""

from __future__ import annotations

import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
PACKAGE_LOGGER_NAME = "amplifier_acp_teams_workiq"
_NOISY_SECRET_LOGGERS = ("websockets", "websockets.client")


def _ensure_private_parent_dir(parent: Path) -> None:
    """Create missing parent directories with 0700 without chmodding pre-existing ones."""
    if parent.exists():
        return
    missing: list[Path] = []
    cur = parent
    while not cur.exists():
        missing.append(cur)
        next_parent = cur.parent
        if next_parent == cur:
            break
        cur = next_parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that creates and rotates log files directly with 0600 on POSIX."""

    def _open(self):  # type: ignore[override]
        if os.name == "posix":
            flags = os.O_WRONLY | os.O_CREAT
            if "a" in self.mode:
                flags |= os.O_APPEND
            elif "w" in self.mode:
                flags |= os.O_TRUNC
            fd = os.open(self.baseFilename, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            return os.fdopen(fd, self.mode, encoding=self.encoding, errors=self.errors)
        return super()._open()


def configure_logging(
    *,
    verbose: bool = False,
    log_file: str | Path | None = None,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
    include_stderr: bool | None = None,
    logger_name: str | None = None,
) -> logging.Logger:
    """Configure console and optional bounded rotating file logging.

    Safe to call multiple times: replaces handlers managed by this helper without
    leaking file descriptors or duplicating log lines.

    To prevent third-party libraries (notably ``websockets.client``) from logging
    ``Authorization: Bearer`` headers at DEBUG level, the root logger stays at
    ``INFO`` even when ``verbose=True``; DEBUG is enabled only on the
    ``amplifier_acp_teams_workiq`` package logger (or an explicit ``logger_name``),
    and ``websockets`` / ``websockets.client`` are pinned to ``INFO``.

    When ``log_file`` is configured and ``include_stderr`` is ``None`` (the default),
    stderr output is disabled automatically if stderr is not a TTY (e.g. LaunchAgent
    or systemd) so service stderr files stay bounded.
    """
    handler_level = logging.DEBUG if verbose else logging.INFO
    target = logging.getLogger(logger_name)

    if logger_name is None:
        # Keep root at INFO so third-party libraries never emit DEBUG wire dumps.
        target.setLevel(logging.INFO)
        logging.getLogger(PACKAGE_LOGGER_NAME).setLevel(handler_level)
    else:
        target.setLevel(handler_level)

    # Explicitly clamp websockets loggers so bearer headers are never logged at DEBUG.
    for third_party in _NOISY_SECRET_LOGGERS:
        if logger_name != third_party:
            logging.getLogger(third_party).setLevel(logging.INFO)

    # Remove previously attached handlers created by configure_logging.
    for existing in list(target.handlers):
        if getattr(existing, "_teams_workiq_managed", False):
            target.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    if include_stderr is None:
        if log_file is not None:
            isatty = getattr(sys.stderr, "isatty", None)
            effective_include_stderr = bool(isatty()) if callable(isatty) else False
        else:
            effective_include_stderr = True
    else:
        effective_include_stderr = include_stderr

    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATEFMT)

    if effective_include_stderr:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(handler_level)
        stream_handler.setFormatter(formatter)
        stream_handler._teams_workiq_managed = True  # type: ignore[attr-defined]
        target.addHandler(stream_handler)

    if log_file is not None:
        if max_bytes < 1024:
            raise ValueError("logging.max_bytes must be >= 1024")
        if backup_count < 1:
            raise ValueError("logging.backup_count must be >= 1 (0 disables rotation)")
        path = Path(log_file).expanduser()
        _ensure_private_parent_dir(path.parent)
        file_handler = _PrivateRotatingFileHandler(
            path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(handler_level)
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
