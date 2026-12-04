"""Mutable restore context threaded through the restore call chain."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from .config import Settings
from .model import WindowNode
from .registry import ClaimedWindows, WindowRegistry


@dataclass
class RestoreContext:
    """Mutable state for a single restore run."""

    settings: Settings = field(default_factory=Settings.from_environment)
    claimed_ids: ClaimedWindows = field(default_factory=ClaimedWindows)
    registry: WindowRegistry = field(default_factory=WindowRegistry)
    current_workspace: str | None = None

    # Windows that could not be restored. One failing app must not stop
    # the rest of the session, so failures are collected here. Launches run
    # in worker threads, so writes are serialized.
    failures: list[str] = field(default_factory=list)

    # Windows that were saved but never came back, such as an app that is
    # no longer installed.
    missing: list[str] = field(default_factory=list)

    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    def add_failure(self, message: str) -> None:
        """Record a failure from any thread.

        One root cause can be hit from more than one place — a staging
        workspace that cannot be focused is retried per workspace group, for
        instance — so a repeat is dropped rather than counted twice.
        """
        with self._lock:
            if message not in self.failures:
                self.failures.append(message)

    def add_missing(self, message: str) -> None:
        """Record a window that did not come back."""
        with self._lock:
            if message not in self.missing:
                self.missing.append(message)

    def discard_missing(self, message: str) -> None:
        """Forget a missing window that was recovered later in the run."""
        with self._lock:
            try:
                self.missing.remove(message)
            except ValueError:
                pass

    # Helium group restore state
    helium_saved_nodes: list[WindowNode] = field(default_factory=list)
    helium_saved_index: dict[int, int] = field(default_factory=dict)
    helium_restored_ids: list[int | None] = field(default_factory=list)
    helium_restore_started: bool = False
    helium_materialized: bool = False

    # Live window placements, from the last tree the restore read. The
    # arrangement asks the tree two questions per window: how deep the
    # focus is, and which workspace a window is on. One read answers
    # both, and the map is kept up to date with every move.
    placements: dict[int, str | None] | None = None

    # Whether the browser may replay its own last session. A restore that
    # covers only one workspace must not, because that would reopen the
    # browser windows saved on every other workspace.
    helium_restore_last_session: bool = True
