"""Tests for bounded rotating file logging and repeated-error deduplication."""

from __future__ import annotations

import os
from pathlib import Path

from amplifier_acp_teams_workiq.logging_utils import ErrorDeduplicator, configure_logging


def test_configure_logging_rotates_and_bounds_disk_usage(tmp_path: Path) -> None:
    log_path = tmp_path / "logs" / "adapter.log"
    logger_name = "test_rotating_teams_workiq"
    log = configure_logging(
        verbose=False,
        log_file=log_path,
        max_bytes=1024,
        backup_count=2,
        include_stderr=False,
        logger_name=logger_name,
    )
    try:
        for i in range(80):
            log.info("message-%03d %s", i, "x" * 60)
        for h in log.handlers:
            h.flush()

        files = sorted(log_path.parent.glob("adapter.log*"))
        assert len(files) <= 3  # active + 2 backups
        assert log_path.is_file()
        assert (log_path.parent / "adapter.log.1").is_file()
        if os.name == "posix":
            assert (log_path.stat().st_mode & 0o777) == 0o600
            assert (log_path.parent.stat().st_mode & 0o777) == 0o700

        # Re-configuring must replace managed handlers rather than duplicate them
        configure_logging(
            verbose=True,
            log_file=log_path,
            max_bytes=1024,
            backup_count=2,
            include_stderr=False,
            logger_name=logger_name,
        )
        assert len(log.handlers) == 1
    finally:
        for h in list(log.handlers):
            log.removeHandler(h)
            h.close()


def test_error_deduplicator_suppresses_repeats_and_emits_summaries() -> None:
    now = [100.0]
    dedup = ErrorDeduplicator(summary_interval_seconds=60.0, clock=lambda: now[0])

    err = RuntimeError("Unknown tool: 'fetch'")

    # 1st error emits full details
    d1 = dedup.record_error(err)
    assert d1.action == "emit_full"
    assert d1.total_count == 1
    assert d1.suppressed_count == 0

    # Repeats inside 60s window are suppressed
    for i in range(5):
        now[0] += 5.0
        dn = dedup.record_error(RuntimeError("Unknown tool: 'fetch'"))
        assert dn.action == "suppress"
        assert dn.total_count == i + 2
        assert dn.suppressed_count == i + 1

    # Once 60s elapses, emits concise summary count and resets suppressed counter
    now[0] += 40.0
    d_sum = dedup.record_error(RuntimeError("Unknown tool: 'fetch'"))
    assert d_sum.action == "emit_summary"
    assert d_sum.suppressed_count == 6
    assert d_sum.total_count == 7

    # More suppressed repeats, then switch to a different error emits previous_summary
    now[0] += 10.0
    assert dedup.record_error(err).action == "suppress"
    now[0] += 10.0
    assert dedup.record_error(err).action == "suppress"
    now[0] += 5.0
    d_new = dedup.record_error(ValueError("Different failure"))
    assert d_new.action == "emit_full"
    assert d_new.previous_summary is not None
    assert "suppressed 2x" in d_new.previous_summary
    assert "total 9x" in d_new.previous_summary

    # Recovery after suppressed occurrences emits recovery summary and resets
    now[0] += 5.0
    assert dedup.record_error(ValueError("Different failure")).action == "suppress"
    recovery = dedup.record_success()
    assert recovery is not None
    assert "suppressed 1x" in recovery
    assert "Different failure" in recovery
    assert dedup.record_success() is None
