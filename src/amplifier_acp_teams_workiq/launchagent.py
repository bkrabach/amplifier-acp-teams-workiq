"""macOS LaunchAgent plist generation for always-on local adapter operation."""

from __future__ import annotations

import os
import plistlib
import shutil
import sys
from pathlib import Path
from typing import Any

DEFAULT_LABEL = "io.constellation.teams-workiq-adapter"


def build_launchagent_plist(
    *,
    executable: str | Path | None = None,
    config_path: str | Path,
    log_dir: str | Path,
    log_file: str | Path | None = None,
    label: str = DEFAULT_LABEL,
) -> dict[str, Any]:
    """Build a macOS LaunchAgent plist dictionary wired for bounded rotating logs."""
    exe = str(executable or shutil.which("teams-workiq") or sys.executable)
    cfg = str(Path(config_path).expanduser().resolve())
    logs = Path(log_dir).expanduser().resolve()
    rotating_log = str(Path(log_file).expanduser().resolve() if log_file else (logs / "adapter.log"))

    if Path(exe).name.startswith("python"):
        program_args = [
            exe,
            "-m",
            "amplifier_acp_teams_workiq.cli",
            "--config",
            cfg,
            "run",
            "--log-file",
            rotating_log,
        ]
    else:
        program_args = [exe, "--config", cfg, "run", "--log-file", rotating_log]

    return {
        "Label": label,
        "ProgramArguments": program_args,
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"),
            "PYTHONUNBUFFERED": "1",
        },
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 5,
        "StandardOutPath": str(logs / "adapter.stdout.log"),
        "StandardErrorPath": str(logs / "adapter.stderr.log"),
    }


def render_launchagent_xml(plist_data: dict[str, Any]) -> str:
    """Serialize a LaunchAgent dictionary to UTF-8 XML."""
    return plistlib.dumps(plist_data, fmt=plistlib.FMT_XML).decode("utf-8")


def write_launchagent_plist(
    plist_data: dict[str, Any],
    *,
    destination: str | Path | None = None,
) -> Path:
    """Write the LaunchAgent plist with 0600 permissions."""
    label = str(plist_data["Label"])
    dest = (
        Path(destination).expanduser()
        if destination
        else Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = plistlib.dumps(plist_data, fmt=plistlib.FMT_XML)
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
    return dest
