#!/usr/bin/env python3
"""Prove container shape repair against a live headless Sway.

The script builds one nested workspace, adopts its live windows, forces one
window out of its saved container, and runs the production reconcile pass.
The final live tree must match the saved shape.
"""

from __future__ import annotations

import subprocess
import sys
import time
from typing import Any

from session_manager import restore
from session_manager.config import Settings
from session_manager.ipc import (
    close_connection,
    get_tree,
    node_pid,
    run_command,
    walk_tree,
)
from session_manager.state import RestoreContext

_DEADLINE = 10.0
_POLL = 0.1


def _run(command: str) -> None:
    """Run one compositor command and refuse a reported failure."""
    result = run_command(command)
    if any(not item.get("success", False) for item in result):
        raise RuntimeError(f"compositor command failed: {command} -> {result}")


def _find_workspace(tree: dict, name: str) -> dict | None:
    """Return the live workspace with the given name."""
    for node in walk_tree(tree):
        if node.get("type") == "workspace" and node.get("name") == name:
            return node
    return None


def _wait_for_workspace(name: str) -> dict:
    """Wait until a live workspace exists."""
    deadline = time.monotonic() + _DEADLINE
    while time.monotonic() < deadline:
        workspace = _find_workspace(get_tree(), name)
        if workspace is not None:
            return workspace
        time.sleep(_POLL)
    raise RuntimeError(f"workspace {name!r} did not appear")


def _wait_for_pid(pid: int) -> int:
    """Wait until a process owns a live window and return its id."""
    deadline = time.monotonic() + _DEADLINE
    while time.monotonic() < deadline:
        for node in walk_tree(get_tree()):
            if (
                node.get("type") in ("con", "floating_con")
                and node_pid(node) == pid
                and isinstance(node.get("id"), int)
            ):
                return node["id"]
        time.sleep(_POLL)
    raise RuntimeError(f"window with pid {pid} did not appear")


def _wait_for_root_child(workspace_name: str, win_id: int) -> dict:
    """Wait until a window is a direct child of its workspace."""
    deadline = time.monotonic() + _DEADLINE
    while time.monotonic() < deadline:
        workspace = _find_workspace(get_tree(), workspace_name)
        if workspace is not None and any(
            child.get("id") == win_id for child in workspace.get("nodes", [])
        ):
            return workspace
        time.sleep(_POLL)
    raise RuntimeError(f"window {win_id} did not leave its saved container")


def _saved_window(live: dict) -> dict:
    """Return a saved window node for a live Sway window."""
    return {
        "type": "window",
        "app_id": live.get("app_id") or "foot",
        "class": "",
        "name": live.get("name") or "",
        "pid": live.get("pid", 0),
        "fullscreen_mode": 0,
        "rect": live.get("rect", {}),
        "marks": [],
        "scratchpad_state": "none",
    }


def _saved_tree(node: dict, ctx: RestoreContext) -> dict[str, Any]:
    """Build a saved node from a live node and adopt its window ids."""
    if node.get("type") in ("con", "floating_con") and (
        node.get("app_id") or node.get("pid")
    ):
        window = _saved_window(node)
        win_id = node.get("id")
        if not isinstance(win_id, int):
            raise RuntimeError(f"live window has no id: {node}")
        ctx.registry.adopt(window, win_id)
        return window
    return {
        "type": "con",
        "layout": node.get("layout") or "splith",
        "nodes": [_saved_tree(child, ctx) for child in node.get("nodes", [])],
        "floating_nodes": [],
    }


def _saved_workspace(live: dict, ctx: RestoreContext) -> dict:
    """Build a saved workspace from the live workspace."""
    return {
        "type": "workspace",
        "name": live["name"],
        "layout": live.get("layout") or "splith",
        "nodes": [_saved_tree(child, ctx) for child in live.get("nodes", [])],
        "floating_nodes": [],
    }


def _launch(name: str) -> subprocess.Popen[bytes]:
    """Launch one foot window for the shape check."""
    return subprocess.Popen(
        ["foot", "-T", name, "-e", "sleep", "600"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _window_by_pid(pid: int) -> dict:
    """Return the live window container owned by a pid."""
    deadline = time.monotonic() + _DEADLINE
    while time.monotonic() < deadline:
        for node in walk_tree(get_tree()):
            if (
                node.get("type") in ("con", "floating_con")
                and node_pid(node) == pid
                and isinstance(node.get("id"), int)
            ):
                return node
        time.sleep(_POLL)
    raise RuntimeError(f"window with pid {pid} did not appear")


def _saved_window_from(live: dict) -> dict:
    """Return a saved window node for a live window."""
    return _saved_window(live)


def _saved_container(nodes: list[dict], layout: str) -> dict:
    """Return a saved container with the given children."""
    return {
        "type": "con",
        "layout": layout,
        "nodes": nodes,
        "floating_nodes": [],
    }


def _saved_workspace_with(name: str, nodes: list[dict]) -> dict:
    """Return a saved workspace with the given root children."""
    return {
        "type": "workspace",
        "name": name,
        "layout": "splith",
        "nodes": nodes,
        "floating_nodes": [],
    }


def _run_shape_case(
    name: str, saved: dict, drift: list[str], ctx: RestoreContext
) -> None:
    """Drift a live workspace, run the production repair, and verify it."""
    _run(f"workspace {name}")
    for command in drift:
        _run(command)
    before = _wait_for_workspace(name)
    expected = restore._saved_shape(saved, ctx)
    if expected is None:
        raise RuntimeError("the saved shape is incomplete")
    if restore._live_shape(before) == expected:
        raise RuntimeError("the forced drift did not change the shape")
    restore._reconcile_container_shapes([saved], ctx, tree=get_tree())
    if ctx.failures:
        raise RuntimeError(f"shape repair reported failures: {ctx.failures}")
    after = _wait_for_workspace(name)
    actual = restore._live_shape(after)
    if actual != expected:
        raise RuntimeError(f"live shape {actual} does not match saved {expected}")
    print(f"{name} shape after repair: {actual}")


def _saved_windows_for_pids(pids: list[int], ctx: RestoreContext) -> list[dict]:
    """Return saved windows for live pids and adopt their live ids."""
    windows = []
    for pid in pids:
        live = _window_by_pid(pid)
        window = _saved_window_from(live)
        ctx.registry.adopt(window, live["id"])
        windows.append(window)
    return windows


def _run_container_first_case(processes: list[subprocess.Popen[bytes]]) -> None:
    """Repair a saved workspace whose first root child is a container."""
    settings = Settings.from_environment()
    _run("workspace shape_container")
    pids = []
    for title in ("container-a", "container-b", "container-c"):
        process = _launch(title)
        processes.append(process)
        pids.append(process.pid)
        _wait_for_pid(process.pid)
    ctx = RestoreContext(settings=settings)
    try:
        windows = _saved_windows_for_pids(pids, ctx)
        saved = _saved_workspace_with(
            "shape_container",
            [
                _saved_container([windows[0], windows[1]], "splitv"),
                windows[2],
            ],
        )
        _run_shape_case("shape_container", saved, [], ctx)
    finally:
        ctx.registry.close()


def _run_sibling_swap_case(processes: list[subprocess.Popen[bytes]]) -> None:
    """Repair a saved workspace whose root siblings are swapped."""
    settings = Settings.from_environment()
    _run("workspace shape_swap")
    pids = []
    for title in ("swap-a", "swap-b"):
        process = _launch(title)
        processes.append(process)
        pids.append(process.pid)
        _wait_for_pid(process.pid)
    ctx = RestoreContext(settings=settings)
    try:
        windows = _saved_windows_for_pids(pids, ctx)
        saved = _saved_workspace_with("shape_swap", [windows[0], windows[1]])
        second_id = _window_by_pid(pids[1])["id"]
        _run_shape_case(
            "shape_swap",
            saved,
            [f"[con_id={second_id}] move left"],
            ctx,
        )
    finally:
        ctx.registry.close()


def main() -> int:
    """Run the live shape repair check."""
    settings = Settings.from_environment()
    if settings.backend != "sway":
        print("shape repair: backend is not sway, skipping", file=sys.stderr)
        return 0

    processes: list[subprocess.Popen[bytes]] = []
    ctx = RestoreContext(settings=settings)
    try:
        _run("workspace shape_check")
        first = _launch("shape-a")
        processes.append(first)
        _wait_for_pid(first.pid)
        second = _launch("shape-b")
        processes.append(second)
        second_id = _wait_for_pid(second.pid)
        _run(f"[con_id={second_id}] focus")
        _run("split v")
        third = _launch("shape-c")
        processes.append(third)
        _wait_for_pid(third.pid)

        live = _wait_for_workspace("shape_check")
        saved = _saved_workspace(live, ctx)
        expected = restore._saved_shape(saved, ctx)
        if expected is None:
            raise RuntimeError("the saved shape is incomplete")

        nested = next(
            node
            for node in live.get("nodes", [])
            if node.get("type") == "con"
            and len(node.get("nodes", [])) >= 2
            and all(child.get("app_id") for child in node["nodes"])
        )
        drifted_id = nested["nodes"][-1]["id"]
        _run(f"[con_id={drifted_id}] move right")
        drifted = _wait_for_root_child("shape_check", drifted_id)
        if restore._live_shape(drifted) == expected:
            raise RuntimeError("the forced drift did not change the shape")

        restore._reconcile_container_shapes([saved], ctx, tree=get_tree())
        if ctx.failures:
            raise RuntimeError(f"shape repair reported failures: {ctx.failures}")

        after = _wait_for_workspace("shape_check")
        actual = restore._live_shape(after)
        if actual != expected:
            raise RuntimeError(f"live shape {actual} does not match saved {expected}")
        print(f"container shape after repair: {actual}")
        _run_container_first_case(processes)
        _run_sibling_swap_case(processes)
        return 0
    finally:
        for process in processes:
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
        try:
            _run("workspace 1")
        except (OSError, RuntimeError) as exc:
            print(f"shape repair cleanup failed: {exc}", file=sys.stderr)
        ctx.registry.close()
        close_connection()


if __name__ == "__main__":
    raise SystemExit(main())
