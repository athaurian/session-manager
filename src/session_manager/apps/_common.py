"""Shared helpers for app launchers."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Placement:
    """Placement rules for one application's floating and hidden windows.

    Attributes:
        geometry_only: A floating window gets saved geometry and fullscreen
            only. The compositor's own rule owns its other state.
        ignore_saved_scratchpad: A floating window ignores its saved
            scratchpad state and stays on its workspace.
        park_only: A hidden window gets its border and is parked. Restore
            sends no workspace, floating, or geometry command for it.
        skip_geometry_verification: The compositor owns this window's
            geometry, so restore does not check a saved rect against it.
    """

    geometry_only: bool = False
    ignore_saved_scratchpad: bool = False
    park_only: bool = False
    skip_geometry_verification: bool = False


def reap_if_needed(proc: subprocess.Popen[bytes] | None) -> None:
    """Reap a Popen if it has already exited to avoid zombies."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            proc.wait(timeout=0)
    except (OSError, subprocess.TimeoutExpired):
        pass


def normalize_title(title: str) -> str:
    """Normalize a window title for comparison.

    Collapse whitespace and lowercase the title.
    """
    return re.sub(r"\s+", " ", title.strip().lower())


def read_cmdline(pid: int) -> list[str]:
    """Read /proc/<pid>/cmdline and return argv as a list of strings."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [p.decode(errors="surrogateescape") for p in raw.split(b"\0") if p]
