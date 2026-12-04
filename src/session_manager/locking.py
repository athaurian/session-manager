"""Interprocess lock for save/restore operations."""

from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager

from .config import SessionPaths


@contextmanager
def operation_lock(paths: SessionPaths) -> Iterator[None]:
    """Serialize session-manager operations across processes."""
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = paths.state_dir / paths.lock_file_name
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
