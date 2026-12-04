"""Calibre ebook viewer: document resolution, state inspection, and restore."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
from collections.abc import Mapping, MutableSet
from pathlib import Path
from typing import Any

from ..config import APP_PROFILES, Settings
from ..ipc import WindowEventWatcher, matching_window_ids
from ..proc_cache import ProcCache
from ._common import reap_if_needed

log = logging.getLogger("session_manager")

# Calibre stores the file name without its extension in `data.name`, so
# the extension has to be added back to find the file on disk. KEPUB is
# the one format whose extension is not its name.
_FORMAT_EXTENSIONS = {"KEPUB": "kepub.epub"}


def _library_file_names(name: str, book_fmt: str) -> list[str]:
    """Return the file names a library entry can have on disk.

    The bare name is kept as well, because an entry may already carry
    its extension.
    """
    ext = _FORMAT_EXTENSIONS.get(book_fmt, book_fmt.lower())
    return [name, f"{name}.{ext}"]


def calibre_title_from_window(name: str) -> tuple[str, str] | None:
    """Parse a Calibre viewer title into a document title and format."""
    match = re.search(r"^(?P<title>.+?) \[(?P<format>[^\]]+)\] — E-book viewer$", name)
    if match:
        return match.group("title").strip(), match.group("format").upper()
    if name == "E-book viewer":
        return "", "EMPTY"
    return None


def _resolve_calibre_document_from_history(
    title: str, fmt: str, config_path: Path | None = None
) -> str | None:
    """Resolve a document path from Calibre's recent-files list."""
    config_path = config_path or Settings.from_environment().paths.calibre_config
    if not config_path.exists():
        return None
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    recent = data.get("session_data", {}).get("standalone_recently_opened", [])
    if not isinstance(recent, list) or not recent:
        return None

    candidates = []
    for entry in recent:
        if not isinstance(entry, dict):
            continue
        json_path = entry.get("pathtoebook", "")
        if not json_path or not Path(json_path).is_file():
            continue
        json_title = entry.get("title", "")
        ext = Path(json_path).suffix.lstrip(".").upper()
        if fmt == "EMPTY":
            continue
        if title == json_title and (fmt == ext or (fmt == "EPUB" and ext == "KEPUB")):
            candidates.append(str(Path(json_path).resolve()))

    unique = sorted(set(candidates))
    return unique[0] if len(unique) == 1 else None


def _resolve_calibre_document_from_library(
    title: str, fmt: str, db_path: Path | None = None
) -> str | None:
    """Resolve a document path from the Calibre library database."""
    db_path = db_path or Settings.from_environment().paths.calibre_db
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None

    try:
        rows = conn.execute(
            "SELECT books.path, data.format, data.name FROM books "
            "LEFT JOIN data ON data.book = books.id WHERE books.title = ? "
            "ORDER BY books.id, data.format",
            (title,),
        ).fetchall()

        candidates = []
        for row in rows:
            book_path = row["path"]
            book_fmt = (row["format"] or "").upper()
            name = row["name"] or ""
            if not book_path or not book_fmt or not name:
                continue
            if (
                fmt != "EMPTY"
                and book_fmt != fmt
                and not (fmt == "EPUB" and book_fmt == "KEPUB")
            ):
                continue
            candidate_dir = db_path.parent / book_path
            for file_name in _library_file_names(name, book_fmt):
                for variant_name in (file_name, file_name.replace(" ", "_")):
                    candidate = candidate_dir / variant_name
                    if candidate.is_file():
                        candidates.append(str(candidate.resolve()))
                        break

        unique = sorted({p for p in candidates if Path(p).is_file()})
        if len(unique) == 1:
            return unique[0]
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return None


def get_ebook_viewer_document(
    title: str, fmt: str, settings: Settings | None = None
) -> str | None:
    """Return the saved document path for an ebook viewer window."""
    if fmt == "EMPTY":
        return ""
    settings = settings or Settings.from_environment()
    doc_path = _resolve_calibre_document_from_history(
        title, fmt, settings.paths.calibre_config
    )
    if doc_path is not None:
        return doc_path
    return _resolve_calibre_document_from_library(title, fmt, settings.paths.calibre_db)


def capture_calibre(
    source: Mapping[str, Any],
    _pid: int,
    _cache: ProcCache,
    settings: Settings | None = None,
) -> dict[str, object]:
    """Return the saved document for an ebook viewer window."""
    parsed = calibre_title_from_window(source.get("name", ""))
    if parsed is None:
        return {"document_path": "", "calibre_format": ""}
    title, fmt = parsed
    return {
        "document_path": get_ebook_viewer_document(title, fmt, settings) or "",
        "calibre_format": fmt,
    }


def launch_ebook_viewer(
    node: Mapping[str, Any], claimed_ids: MutableSet[int]
) -> int | None:
    """Launch the ebook viewer and return its window id."""
    from .generic import wait_for_app_window

    document_path = node.get("document_path", "")
    app_id = "calibre-ebook-viewer"
    class_name = node.get("class", "")

    if document_path and Path(document_path).is_file():
        cmd = ["ebook-viewer", document_path]
    else:
        cmd = ["ebook-viewer"]

    profile = APP_PROFILES[app_id]
    baseline_ids = set(matching_window_ids(app_id, class_name))

    proc = None
    with WindowEventWatcher() as watcher:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            win_id = wait_for_app_window(
                app_id,
                class_name,
                watcher,
                settle=profile["settle"],
                reject_floating=profile["reject_floating"],
                timeout=profile["timeout"],
                baseline_ids=baseline_ids,
                claimed_ids=claimed_ids,
                process=proc,
                fail_fast_on_exit=True,
            )
        finally:
            reap_if_needed(proc)

    if win_id:
        claimed_ids.add(win_id)
    return win_id
