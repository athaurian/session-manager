"""Zathura document viewer: state inspection and restore."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Mapping, MutableSet
from pathlib import Path
from typing import Any

from ..config import (
    APP_PROFILES,
    ZATHURA_DBUS_TIMEOUT,
    ZATHURA_GOTO_PAGE_DEADLINE,
)
from ..ipc import WindowEventWatcher
from ..proc_cache import ProcCache
from ._common import read_cmdline, reap_if_needed


def _dbus_name(pid: int) -> str:
    """Return the D-Bus name a zathura instance registers for its pid."""
    return f"org.pwmt.zathura.PID-{pid}"


def get_zathura_info(pid: int) -> tuple[str, int]:
    """Return the document path and page number for a zathura window."""
    bus_name = _dbus_name(pid)
    doc_path, page_num = "", 0
    try:
        r = subprocess.run(
            [
                "busctl",
                "--user",
                "get-property",
                bus_name,
                "/org/pwmt/zathura",
                "org.pwmt.zathura",
                "filename",
            ],
            capture_output=True,
            text=True,
            timeout=ZATHURA_DBUS_TIMEOUT,
            check=False,
        )
        if r.returncode == 0 and '"' in r.stdout:
            doc_path = r.stdout.split('"')[1]
    except (subprocess.SubprocessError, OSError, ValueError):
        pass

    if doc_path:
        try:
            r = subprocess.run(
                [
                    "busctl",
                    "--user",
                    "get-property",
                    bus_name,
                    "/org/pwmt/zathura",
                    "org.pwmt.zathura",
                    "pagenumber",
                ],
                capture_output=True,
                text=True,
                timeout=ZATHURA_DBUS_TIMEOUT,
                check=False,
            )
            if r.returncode == 0:
                page_num = int(r.stdout.split()[-1])
        except (subprocess.SubprocessError, OSError, ValueError):
            pass
        return doc_path, page_num

    for arg in read_cmdline(pid)[1:]:
        if arg and not arg.startswith("-") and Path(arg).is_file():
            return arg, 0
    return "", 0


def capture_zathura(
    _source: Mapping[str, Any],
    pid: int,
    _cache: ProcCache,
) -> dict[str, object]:
    """Return the saved document and page for a zathura window."""
    doc, page = get_zathura_info(pid)
    return {"document_path": doc, "page_number": page}


def launch_zathura(node: Mapping[str, Any], claimed_ids: MutableSet[int]) -> int | None:
    """Launch zathura and return its window id."""
    from .generic import wait_for_window_by_pid

    doc_path = node.get("document_path", "")
    page_num = node.get("page_number", 0)
    document = doc_path if doc_path and Path(doc_path).is_file() else ""
    profile = APP_PROFILES["org.pwmt.zathura"]

    cmd: list[str] = ["zathura"]
    if document:
        cmd.append(document)

    proc = None
    with WindowEventWatcher() as watcher:
        proc = subprocess.Popen(
            cmd,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            win_id = wait_for_window_by_pid(
                watcher,
                proc.pid,
                "org.pwmt.zathura",
                timeout=profile["timeout"],
                process=proc,
                fail_fast_on_exit=True,
            )
        finally:
            reap_if_needed(proc)

    if not win_id:
        return None
    claimed_ids.add(win_id)

    if page_num and document:
        # D-Bus name is only registered after the document loads. Poll the
        # bus instead of sleeping blindly.
        bus_name = _dbus_name(proc.pid)
        deadline = time.monotonic() + ZATHURA_GOTO_PAGE_DEADLINE
        while time.monotonic() < deadline:
            r = subprocess.run(
                [
                    "busctl",
                    "--user",
                    "call",
                    bus_name,
                    "/org/pwmt/zathura",
                    "org.pwmt.zathura",
                    "GotoPage",
                    "u",
                    str(page_num),
                ],
                capture_output=True,
                timeout=ZATHURA_DBUS_TIMEOUT,
                check=False,
            )
            if r.returncode == 0:
                break
            time.sleep(0.1)

    return win_id
