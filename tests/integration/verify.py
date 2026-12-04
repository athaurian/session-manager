#!/usr/bin/env python3
"""Compares a saved session payload with a live i3/Sway tree.

The integration scripts save a controlled set of windows, kill them, restore
them, and then run this comparison. It checks that every restored window came
back on the same workspace with the same geometry.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

# Bars are managed by the compositor and are intentionally never saved.
IGNORED_APPS = frozenset({"i3bar", "swaybar"})


def _app_id(node: dict) -> str:
    props = node.get("window_properties") or {}
    return str(
        node.get("app_id") or props.get("class") or props.get("instance") or ""
    ).lower()


def _rect_for(workspace: str, rect: dict) -> dict:
    """Hidden scratchpad geometry is not user-visible, so do not compare it."""
    return {} if workspace == "__i3_scratch" else rect


def _find_saved_frame(node: dict) -> dict | None:
    """Return the saved frame rect of a window node."""
    if node.get("type") == "window":
        rect = node.get("rect")
        return rect if isinstance(rect, dict) else None
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        found = _find_saved_frame(child)
        if found is not None:
            return found
    return None


def _find_saved_floating_frame(payload: dict, workspace: str) -> dict | None:
    """Return the saved frame rect of the first floating window on a workspace."""
    for entry in payload.get("workspaces", []):
        if not isinstance(entry, dict) or entry.get("name") != workspace:
            continue
        for node in entry.get("floating_nodes", []):
            found = _find_saved_frame(node)
            if found is not None:
                return found
    return None


def _find_window_rect(node: dict) -> dict | None:
    """Return the first non-empty window_rect under a live container."""
    window_rect = node.get("window_rect")
    if (
        isinstance(window_rect, dict)
        and window_rect.get("width")
        and window_rect.get("height")
    ):
        return window_rect
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        found = _find_window_rect(child)
        if found is not None:
            return found
    return None


def _find_live_floating_client(
    node: dict, workspace: str, current: str | None = None
) -> tuple[dict, dict] | None:
    """Return the frame and client rect of a floating window on a workspace."""
    if node.get("type") == "workspace":
        current = str(node.get("name", ""))
    if node.get("type") == "floating_con" and current == workspace:
        frame = node.get("rect")
        window_rect = _find_window_rect(node)
        if isinstance(frame, dict) and window_rect is not None:
            return frame, window_rect
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        found = _find_live_floating_client(child, workspace, current)
        if found is not None:
            return found
    return None


def _client_rect_problem(
    saved_frame: dict, live_frame: dict, window_rect: dict
) -> str | None:
    """Return why the live client rect does not match the saved frame, if it does not."""
    left = window_rect.get("x")
    top = window_rect.get("y")
    width = window_rect.get("width")
    height = window_rect.get("height")
    frame_width = live_frame.get("width")
    frame_height = live_frame.get("height")
    values = (left, top, width, height, frame_width, frame_height)
    if not all(isinstance(value, int) for value in values):
        return "window_rect or frame rect is missing"
    right = frame_width - left - width
    bottom = frame_height - top - height
    if min(left, top, right, bottom) < 0:
        return (
            "negative frame margins: "
            f"left={left} top={top} right={right} bottom={bottom}"
        )
    expected = {
        "x": saved_frame.get("x", 0) + left,
        "y": saved_frame.get("y", 0) + top,
        "width": saved_frame.get("width", 0) - left - right,
        "height": saved_frame.get("height", 0) - top - bottom,
    }
    actual = {
        "x": live_frame.get("x", 0) + left,
        "y": live_frame.get("y", 0) + top,
        "width": width,
        "height": height,
    }
    if expected != actual:
        return f"client rect {actual} != expected {expected}"
    return None


def _saved_windows(payload: dict) -> list[tuple[str, str, dict]]:
    windows: list[tuple[str, str, dict]] = []

    def walk(node: dict, workspace: str) -> None:
        if node.get("type") == "window":
            windows.append(
                (workspace, _app_id(node), _rect_for(workspace, node.get("rect", {})))
            )
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            walk(child, workspace)

    for workspace in payload.get("workspaces", []):
        if not isinstance(workspace, dict):
            continue
        name = str(workspace.get("name", ""))
        for child in workspace.get("nodes", []) + workspace.get("floating_nodes", []):
            walk(child, name)
    for node in payload.get("hidden_scratchpad", []):
        walk(node, "__i3_scratch")
    return windows


def _live_windows(tree: dict) -> list[tuple[str, str, dict]]:
    windows: list[tuple[str, str, dict]] = []

    def walk(node: dict, workspace: str) -> None:
        if node.get("type") == "workspace":
            workspace = str(node.get("name", ""))
        if node.get("type") in ("con", "floating_con"):
            app_id = _app_id(node)
            if app_id and app_id not in IGNORED_APPS:
                windows.append(
                    (
                        workspace,
                        app_id,
                        _rect_for(workspace, node.get("rect", {})),
                    )
                )
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            walk(child, workspace)

    walk(tree, "")
    return windows


def _key(window: tuple[str, str, dict]) -> str:
    return json.dumps(window, sort_keys=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--saved", required=True, help="saved session JSON")
    parser.add_argument("--tree", required=True, help="live tree JSON")
    parser.add_argument(
        "--client-rect-workspace",
        default=None,
        help="verify the client rect of the floating window on this workspace (i3)",
    )
    args = parser.parse_args()

    payload = json.loads(pathlib.Path(args.saved).read_text(encoding="utf-8"))
    tree = json.loads(pathlib.Path(args.tree).read_text(encoding="utf-8"))
    expected = sorted(_saved_windows(payload), key=_key)
    actual = sorted(_live_windows(tree), key=_key)

    if expected != actual:
        print("saved windows:", file=sys.stderr)
        for window in expected:
            print(" ", window, file=sys.stderr)
        print("live windows:", file=sys.stderr)
        for window in actual:
            print(" ", window, file=sys.stderr)
        return 1

    if args.client_rect_workspace:
        saved_frame = _find_saved_floating_frame(payload, args.client_rect_workspace)
        live = _find_live_floating_client(tree, args.client_rect_workspace)
        if saved_frame is None or live is None:
            print(
                f"client rect data missing for workspace {args.client_rect_workspace}",
                file=sys.stderr,
            )
            return 1
        problem = _client_rect_problem(saved_frame, live[0], live[1])
        if problem:
            print(f"client rect check failed: {problem}", file=sys.stderr)
            return 1
        print(f"checked client rect on workspace {args.client_rect_workspace}: {live}")

    print(f"checked {len(actual)} windows: {actual}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
