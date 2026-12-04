"""Generic app launcher and the central launch dispatcher."""

from __future__ import annotations

import logging
import shlex
import subprocess
import time
from collections.abc import Mapping, MutableSet
from pathlib import Path
from typing import Any

from ..config import (
    APP_ID_COMMANDS,
    APP_PROFILES,
    APP_WAIT_TIMEOUT,
    DEFAULT_APP_PROFILE,
    WINDOW_SETTLE_POLL_INTERVAL,
    WINDOW_TREE_SCAN_INTERVAL,
    canonical_app_id,
)
from ..ipc import (
    WindowEventWatcher,
    get_tree,
    matches_app,
    matching_window_ids,
    node_app_id,
    node_pid,
    walk_tree,
)
from ._common import reap_if_needed

log = logging.getLogger("session_manager")


def _desktop_entry(candidate: str) -> str:
    """Return the desktop entry id for a candidate, if there is one.

    Desktop entry names keep the case their vendor chose, so an id that is
    only known in lower case still has to find its file. The name that is
    returned is the one on disk, because `gtk-launch` needs it.
    """
    if not candidate:
        return ""
    for apps_dir in (
        Path.home() / ".local" / "share" / "applications",
        Path("/usr/share/applications"),
    ):
        direct = apps_dir / f"{candidate}.desktop"
        if direct.exists():
            return candidate
        try:
            entries = sorted(apps_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.name.endswith(".desktop"):
                continue
            if entry.name[: -len(".desktop")].lower() == candidate.lower():
                return entry.name[: -len(".desktop")]
    return ""


def get_cmd_from_app_id(app_id: str, class_name: str) -> list[str] | None:
    """Return a launch command for an app identity, if one is known.

    Return None for apps that have a dedicated launcher.
    """
    canonical = canonical_app_id(app_id)
    # The handler table is the single list of apps that have their own
    # launcher; only the fallback handler starts from a command.
    from .handlers import handler_for

    if handler_for(canonical).dedicated:
        return None
    cmd = APP_ID_COMMANDS.get(canonical)
    if cmd:
        return shlex.split(cmd)
    desktop_id = canonical or class_name
    for candidate in (desktop_id, class_name):
        found = _desktop_entry(candidate)
        if found:
            return ["gtk-launch", found]
    return []


def find_unclaimed_window(
    app_id: str,
    class_name: str,
    baseline_ids: set[int] | None = None,
    reject_floating: bool = False,
    claimed_ids: MutableSet[int] | None = None,
) -> int | None:
    """Return an unclaimed live window that matches an app identity."""
    baseline = baseline_ids or set()
    claimed = claimed_ids or set()
    for n in walk_tree(get_tree()):
        if n.get("type") not in ("con", "floating_con"):
            continue
        cid = n.get("id")
        if (
            cid is not None
            and matches_app(n, app_id, class_name)
            and cid not in claimed
            and cid not in baseline
            and not (reject_floating and n.get("type") == "floating_con")
        ):
            return cid
    return None


def _process_exited(process: object | None) -> bool:
    """Report whether a launched process has exited."""
    if process is None:
        return False
    try:
        return process.poll() is not None  # type: ignore[attr-defined]
    except OSError:
        return True


def wait_for_app_window(
    app_id: str,
    class_name: str,
    watcher: WindowEventWatcher,
    *,
    settle: float = DEFAULT_APP_PROFILE["settle"],
    reject_floating: bool = DEFAULT_APP_PROFILE["reject_floating"],
    timeout: float = DEFAULT_APP_PROFILE["timeout"],
    baseline_ids: set[int] | None = None,
    claimed_ids: MutableSet[int] | None = None,
    process: object | None = None,
    fail_fast_on_exit: bool = False,
) -> int | None:
    """Wait for a newly launched window and return its id."""
    baseline = baseline_ids or set()
    claimed = claimed_ids or set()
    deadline = time.monotonic() + timeout
    candidates: dict[int, dict] = {}

    while True:
        now = time.monotonic()
        if now >= deadline:
            break

        ready = sorted(
            (info["t"], cid)
            for cid, info in candidates.items()
            if (now - info["t"]) >= settle
            and not (reject_floating and info["floating"])
        )
        if ready:
            return ready[0][1]

        if fail_fast_on_exit and not candidates and _process_exited(process):
            break

        ev = watcher.get(
            timeout=min(WINDOW_SETTLE_POLL_INTERVAL, max(0.01, deadline - now))
        )
        if ev is None:
            continue

        cid = ev.container.get("id")
        if cid is None:
            continue

        if ev.change == "new":
            if cid in claimed or cid in baseline:
                continue
            if not matches_app(ev.container, app_id, class_name):
                continue
            candidates[cid] = {
                "t": ev.timestamp,
                "floating": ev.container.get("type") == "floating_con",
            }
        elif ev.change == "floating":
            if cid in candidates:
                candidates[cid]["floating"] = ev.container.get("type") == "floating_con"
        elif ev.change == "close":
            candidates.pop(cid, None)

    if candidates:
        tiled = sorted(
            (info["t"], cid) for cid, info in candidates.items() if not info["floating"]
        )
        if tiled:
            return tiled[0][1]
        if not reject_floating:
            return min((info["t"], cid) for cid, info in candidates.items())[1]

    return find_unclaimed_window(
        app_id,
        class_name,
        baseline_ids=baseline,
        reject_floating=reject_floating,
        claimed_ids=claimed,
    )


def window_with_pid(pid: int, app_id: str, tree: dict | None = None) -> int | None:
    """Return the id of the live window that `pid` owns, or None.

    A caller can supply the tree that it has read already. This prevents a
    second read of the tree.

    Args:
        pid: The pid of the process that owns the window.
        app_id: The app identity that the window must have.
        tree: A tree that the caller read already, or None to read one.

    Returns:
        The id of the window, or None when no window matches.
    """
    if tree is None:
        tree = get_tree()
    for n in walk_tree(tree):
        if (
            n.get("type") in ("con", "floating_con")
            and node_pid(n) == pid
            and matches_app(n, app_id, "")
            and n.get("id") is not None
        ):
            return n["id"]
    return None


def wait_for_window_by_pid(
    watcher: WindowEventWatcher,
    pid: int,
    app_id: str,
    *,
    timeout: float = APP_WAIT_TIMEOUT,
    process: object | None = None,
    fail_fast_on_exit: bool = False,
) -> int | None:
    """Wait for the window with the given pid to appear.

    Match on pid exactly, so there is no title ambiguity. The tree is also
    scanned while waiting: an i3 window event can arrive without a usable
    pid, and a missed event must not turn into a full-timeout stall. The scan
    is rate-limited because reading a pid on i3 costs an X11 query per window.

    `process` lets the wait end as soon as the launched program exits without
    opening a window, instead of waiting out the whole timeout.
    """
    deadline = time.monotonic() + timeout
    next_scan = 0.0
    while time.monotonic() < deadline:
        if fail_fast_on_exit and _process_exited(process):
            return None

        remaining = max(0.01, deadline - time.monotonic())
        ev = watcher.get(timeout=min(0.25, remaining))
        if ev is not None and ev.change == "new":
            cont = ev.container
            if node_pid(cont) == pid and cont.get("id") is not None:
                return cont["id"]

        now = time.monotonic()
        if now >= next_scan:
            found = window_with_pid(pid, app_id)
            if found is not None:
                return found
            next_scan = now + WINDOW_TREE_SCAN_INTERVAL

    return window_with_pid(pid, app_id)


def launch_and_get_id(
    node: Mapping[str, Any], claimed_ids: MutableSet[int]
) -> int | None:
    """Launch or locate the window for a saved node."""
    from .handlers import handler_for

    # A saved window always carries an app_id, but a hand-written or older
    # payload may only have its WM_CLASS; node_app_id falls back to it.
    handler = handler_for(node_app_id(node))
    if handler.launch is None:
        return None
    return handler.launch(node, claimed_ids)


def launch_generic(node: Mapping[str, Any], claimed_ids: MutableSet[int]) -> int | None:
    """Launch an app from its command or desktop entry, and return its window."""
    app_id = node_app_id(node)
    class_name = node.get("class", "")

    cmd_args = get_cmd_from_app_id(app_id, class_name)
    if not cmd_args:
        log.info("No launch command for %s (class %s); skipping", app_id, class_name)
        return None

    profile = APP_PROFILES.get(app_id, DEFAULT_APP_PROFILE)
    baseline_ids = set(matching_window_ids(app_id, class_name))
    if profile.get("singleton") and baseline_ids:
        log.info("Skipping %s: instance already exists", app_id)
        return None

    # `gtk-launch` starts the app and exits straight away, so its process is
    # gone before the window appears. Treating that exit as a failed launch
    # would abandon the app while it is still starting.
    fail_fast_on_exit = app_id in APP_ID_COMMANDS and cmd_args[0] != "gtk-launch"

    win_id = None
    proc = None
    with WindowEventWatcher() as watcher:
        proc = subprocess.Popen(
            cmd_args,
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
                fail_fast_on_exit=fail_fast_on_exit,
            )
        finally:
            reap_if_needed(proc)

    if win_id:
        claimed_ids.add(win_id)
    return win_id
