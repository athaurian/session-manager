"""Session restore orchestration."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import suppress
from functools import partial
from typing import Any, cast

from .apps.generic import launch_and_get_id, window_with_pid
from .apps.handlers import handler_for
from .apps.helium import (
    collect_helium_nodes,
    get_helium_restored_id,
    restore_helium_group,
)
from .background import restore_background_apps
from .config import (
    APP_PROFILES,
    DEFAULT_APP_PROFILE,
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    RESTORE_STAGING_WORKSPACE,
    SCRATCH_RESTORE_WORKSPACE,
    SCRATCHPAD_WORKSPACE,
    STAGING_WORKSPACES,
    Settings,
    canonical_app_id,
)
from .ipc import (
    close_connection,
    get_tree,
    is_window_node,
    node_app_id,
    node_pid,
    run_command,
    run_command_logged,
    settings_context,
    walk_tree,
)
from .locking import operation_lock
from .logging_setup import notify
from .model import (
    BackgroundApp,
    ContainerNode,
    ScratchpadNode,
    Snapshot,
    SnapshotNode,
    StateValidationError,
    WindowNode,
    WorkspaceNode,
)
from .proc_cache import ProcCache
from .session_env import apply_compositor_env
from .state import RestoreContext

log = logging.getLogger("session_manager")

# Log command failures but never abort the walk. Stale con_id and closed window
# failures are expected during restore.
cmd = run_command_logged

_WORKSPACE_SAFE = re.compile(r"^[A-Za-z0-9_.:-]+$")

# Marks are plain identifiers, so anything else is refused rather than
# quoted into the compositor command language.
_MARK_SAFE = re.compile(r"^[A-Za-z0-9_.:-]+$")

# Layout names each compositor accepts in its `layout` command. i3 and Sway
# disagree: Sway has no "stacked" command and i3 has no "tiling"/"floating".
_LAYOUTS: dict[str, frozenset[str]] = {
    "i3": frozenset(
        {"default", "stacked", "stacking", "tabbed", "splitv", "splith", "toggle"}
    ),
    "sway": frozenset({"default", "stacking", "tabbed", "splitv", "splith", "toggle"}),
}

# An application asks for its own size right after it maps, and that request
# can land after the restore placed the window. The tree is polled until the
# rects stop changing, so the request is seen before the geometry is judged.
_GEOMETRY_SETTLE_TIMEOUT = 2.0
_GEOMETRY_POLL_INTERVAL = 0.05

# An application can replace the window that it maps. The restore reads the
# tree repeatedly until the containers do not change. A container that dies
# while its process lives is given this time to be replaced.
_PLACEMENT_SETTLE_TIMEOUT = 2.0

# Parking a window can take more than one compositor command. Each attempt
# reads the tree until the window reaches the scratchpad or the deadline
# passes. The attempts share one upper bound.
_SCRATCHPAD_PARK_TIMEOUT = 1.0
_SCRATCHPAD_PARK_ATTEMPTS = 3
_SCRATCHPAD_POLL_INTERVAL = 0.05

# A saved window, its live id, its workspace, the rect to request, and the
# rect to compare with the live tree. The last two differ on i3, where the
# saved rect is a frame rect and the live rect is a derived client rect.
GeometryTarget = tuple[WindowNode, int, str, Mapping[str, Any], Mapping[str, Any]]


def _quote_token(name: str) -> str:
    """Quote a name for the compositor command language when it needs it."""
    if _WORKSPACE_SAFE.match(name):
        return name
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _workspace_cmd(name: str) -> str:
    """Build a workspace command, quoting names that contain separators."""
    return f"workspace {_quote_token(name)}"


def _move_to_workspace_cmd(win_id: int, name: str) -> str:
    """Build a command that moves a window to a named workspace."""
    return f"[con_id={win_id}] move to workspace {_quote_token(name)}"


def _finite_int(value: Any) -> int | None:
    """Return a value as a plain int, or None when it is not a finite number.

    Booleans are not numbers here, and NaN or infinity is refused, so a
    malformed state file can never put arbitrary text into a compositor
    command.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return int(value)


def _rect_number(rect: Mapping[str, Any], key: str, default: int) -> int:
    """Return a rect member as a plain int, defaulted when it is not one."""
    value = _finite_int(rect.get(key, default))
    return default if value is None else value


def _normalise_restore_payload(
    payload: Any,
) -> tuple[
    list[WorkspaceNode],
    list[ScratchpadNode],
    list[BackgroundApp] | None,
    str | None,
]:
    """Return saved workspaces, scratchpad, background apps, and focus.

    Accept both the current object payload and the legacy list of
    workspaces. Nodes that cannot be used are dropped with a warning instead
    of rejecting the rest of the session.
    """
    snapshot = Snapshot.from_payload(payload)
    for issue in snapshot.issues:
        log.warning("Session payload issue: %s", issue)
    workspaces = [
        ws for ws in snapshot.workspaces if ws.get("name") not in STAGING_WORKSPACES
    ]
    focused = snapshot.focused_workspace
    if focused in STAGING_WORKSPACES:
        focused = None
    return (
        workspaces,
        snapshot.hidden_scratchpad,
        snapshot.background_apps,
        focused,
    )


def _iter_windows(node: SnapshotNode) -> Iterator[WindowNode]:
    """Yield the windows in a saved subtree, flattening containers."""
    if node.get("type") == "window":
        yield cast(WindowNode, node)
        return
    container = cast(ContainerNode | WorkspaceNode, node)
    for child in container.get("nodes", []) + container.get("floating_nodes", []):
        yield from _iter_windows(child)


def _same_app_identity(live: dict, saved: WindowNode) -> bool:
    """Report whether a live window carries a saved window's app identity."""
    app_id = saved.get("app_id")
    if isinstance(app_id, str) and app_id:
        saved_id = canonical_app_id(app_id)
        handler = handler_for(saved_id)
        if handler.same_identity is not None:
            return handler.same_identity(live, saved)
        return node_app_id(live) == saved_id
    class_name = saved.get("class")
    return (
        isinstance(class_name, str)
        and bool(class_name)
        and node_app_id(live) == canonical_app_id(class_name)
    )


def _same_saved_window(live: dict, saved: WindowNode, live_pid: int) -> bool:
    """Report whether the pid or the exact title also identifies the window.

    App identity alone is not enough, because one session can hold several
    windows of the same application.
    """
    pid = saved.get("pid")
    if isinstance(pid, int) and pid > 0 and live_pid == pid:
        return True
    name = saved.get("name")
    return isinstance(name, str) and bool(name) and live.get("name") == name


def _live_window_nodes(tree: dict) -> list[dict]:
    """Return the window containers in a live tree."""
    return [
        node
        for node in walk_tree(tree)
        if node.get("type") in ("con", "floating_con") and is_window_node(node)
    ]


def _saved_cwd(node: WindowNode) -> str | None:
    """Return the working directory saved for a window."""
    cwd = node.get("cwd")
    return cwd if isinstance(cwd, str) and cwd else None


def _live_window_cwd(pid: int) -> str | None:
    """Return the working directory of a live window's process."""
    if pid <= 0:
        return None
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None


def _adopt_live_windows(nodes: list[WindowNode], ctx: RestoreContext) -> None:
    """Reuse saved windows that are already live instead of launching them.

    A restore that was interrupted, or one run over a session that is still
    up, should heal what survived rather than duplicate every window. Each
    live window is claimed at most once, so two saved windows never resolve
    to the same one.

    A grouped app is left to its own group restore, which already matches
    its windows by title.
    """
    candidates = [
        node
        for node in nodes
        if handler_for(canonical_app_id(node_app_id(node))).adoptable
    ]
    if not candidates:
        return
    try:
        tree = get_tree()
    except OSError as exc:
        log.info("Cannot read the live tree to reuse windows: %s", exc)
        return
    live_windows = _live_window_nodes(tree)
    placements = _live_window_placements(tree)
    # A parked or scratchpad window must never satisfy the working-directory
    # fallback. Its directory says nothing about the visible window that the
    # session saved.
    visible_windows = [
        live
        for live in live_windows
        if placements.get(live["id"]) != SCRATCHPAD_WORKSPACE
    ]

    # i3 reports no pid on the container, so the X11 lookup runs only for a
    # window that already matches the app and only once per live window.
    live_pids: dict[int, int] = {}
    reused = 0
    for node in candidates:
        for live in live_windows:
            win_id = live["id"]
            if win_id in ctx.claimed_ids:
                continue
            if not _same_app_identity(live, node):
                continue
            if win_id not in live_pids:
                live_pids[win_id] = node_pid(live)
            if not _same_saved_window(live, node, live_pids[win_id]):
                continue
            ctx.claimed_ids.add(win_id)
            ctx.registry.adopt(node, win_id)
            reused += 1
            log.info("Reusing live window %s for %s", win_id, _failure_label(node))
            break

    reused += _adopt_by_working_directory(candidates, visible_windows, live_pids, ctx)
    if reused:
        log.info("Reused %d live window(s) instead of launching them", reused)


def _adopt_by_working_directory(
    candidates: list[WindowNode],
    live_windows: list[dict],
    live_pids: dict[int, int],
    ctx: RestoreContext,
) -> int:
    """Reuse a unique live window whose app and working directory match.

    App identity alone cannot choose between two windows of one application.
    A matching working directory adds one conservative signal. The function
    claims a window only when exactly one saved window and exactly one live
    window remain for that app and directory. An ambiguous window is never
    claimed.

    Args:
        candidates: The saved windows that may be adopted.
        live_windows: The live window containers.
        live_pids: A cache of live window pids.
        ctx: The restore context that holds the registry and claim set.

    Returns:
        The number of windows that this function adopted.
    """
    remaining = [node for node in candidates if not ctx.registry.has(node)]
    if not remaining:
        return 0

    matches: dict[int, set[int]] = {}
    live_counts: dict[int, int] = {}
    live_cwds: dict[int, str | None] = {}
    for node in remaining:
        saved_cwd = _saved_cwd(node)
        if saved_cwd is None:
            continue
        found: set[int] = set()
        for live in live_windows:
            win_id = live["id"]
            if win_id in ctx.claimed_ids:
                continue
            if not _same_app_identity(live, node):
                continue
            if win_id not in live_pids:
                live_pids[win_id] = node_pid(live)
            if win_id not in live_cwds:
                live_cwds[win_id] = _live_window_cwd(live_pids[win_id])
            if live_cwds[win_id] != saved_cwd:
                continue
            found.add(win_id)
        if not found:
            continue
        matches[id(node)] = found
        for win_id in found:
            live_counts[win_id] = live_counts.get(win_id, 0) + 1

    adopted = 0
    for node in remaining:
        node_matches = matches.get(id(node))
        if node_matches is None or len(node_matches) != 1:
            continue
        win_id = next(iter(node_matches))
        if live_counts.get(win_id) != 1:
            continue
        ctx.claimed_ids.add(win_id)
        ctx.registry.adopt(node, win_id)
        adopted += 1
        log.info(
            "Reusing live window %s for %s by working directory",
            win_id,
            _failure_label(node),
        )
    return adopted


def _launch_units(nodes: list[WindowNode]) -> list[list[WindowNode]]:
    """Group saved nodes into independent launch units.

    A unit launches once. Windows matched by pid are independent, so each
    gets its own unit and they all start together. Windows matched by app
    identity share one unit per app: two concurrent launches of the same app
    could otherwise claim each other's window. A grouped app is restored by
    its own group pass instead.
    """
    units: dict[tuple[str, ...], list[WindowNode]] = {}
    for node in nodes:
        app_id = canonical_app_id(node_app_id(node))
        handler = handler_for(app_id)
        if handler.grouped:
            continue
        key: tuple[str, ...]
        if handler.pid_matched:
            key = ("node", str(id(node)))
        else:
            key = ("app", app_id, str(node.get("class", "")))
        units.setdefault(key, []).append(node)
    return list(units.values())


def _run_launch_unit(nodes: list[WindowNode], ctx: RestoreContext) -> None:
    """Launch one unit's windows and record the ids they came back with."""
    for node in nodes:
        try:
            win_id = launch_and_get_id(node, ctx.claimed_ids)
        except Exception as exc:
            log.exception("Failed to launch %s", _failure_label(node))
            ctx.add_failure(f"{_failure_label(node)}: {exc}")
            win_id = None
        ctx.registry.record(node, win_id, pid=_launched_window_pid(win_id))


def _launched_window_pid(win_id: int | None) -> int | None:
    """Return the pid of the window that the launch bound.

    The restore must read the pid while the window is in the tree. An
    application can replace its window. The pid of the replacement window
    stays the same.
    """
    if not win_id:
        return None
    try:
        tree = get_tree()
    except OSError:
        return None
    for node in walk_tree(tree):
        if node.get("id") != win_id:
            continue
        if node.get("type") not in ("con", "floating_con"):
            return None
        pid = node_pid(node)
        return pid if pid > 0 else None
    return None


def _rebind_window(
    node: WindowNode, win_id: int, pid: int, replacement: int, ctx: RestoreContext
) -> None:
    """Bind one saved node to the live window that replaced its window.

    The claim set moves with the bind. Thus no other saved node can claim
    the replacement window.
    """
    ctx.claimed_ids.discard(win_id)
    ctx.claimed_ids.add(replacement)
    ctx.registry.rebind(node, replacement)
    log.info(
        "Re-bound %s from gone container %d to %d (pid %d)",
        _failure_label(node),
        win_id,
        replacement,
        pid,
    )


def _await_replacements(
    pending: dict[int, list[tuple[WindowNode, int]]], ctx: RestoreContext
) -> int:
    """Wait for the live processes to map the replacement windows.

    An application can destroy the window that the launch bound. The
    application maps the window that the session saved a short time later.
    The replacement window has the same pid.

    The wait stops when one of these conditions occurs:
      * The process of a pending pid does not live.
      * The replacement windows are found.
      * The deadline is reached.

    Args:
        pending: The live pids and the saved nodes of the dead containers.
        ctx: The restore context that holds the registry and the claim set.

    Returns:
        The number of nodes that this function bound again.
    """
    deadline = time.monotonic() + _PLACEMENT_SETTLE_TIMEOUT
    rebound = 0
    while pending:
        if not any(_pid_is_alive(pid) for pid in pending):
            return rebound
        try:
            tree = get_tree()
        except OSError:
            return rebound
        for pid in list(pending):
            remaining: list[tuple[WindowNode, int]] = []
            for node, win_id in pending[pid]:
                app_id = canonical_app_id(node_app_id(node))
                replacement = window_with_pid(pid, app_id, tree)
                if replacement is None or replacement in ctx.claimed_ids:
                    remaining.append((node, win_id))
                    continue
                _rebind_window(node, win_id, pid, replacement, ctx)
                rebound += 1
            if remaining:
                pending[pid] = remaining
            else:
                del pending[pid]
        if time.monotonic() >= deadline:
            return rebound
        time.sleep(_GEOMETRY_POLL_INTERVAL)
    return rebound


def _pid_is_alive(pid: int) -> bool:
    """Report whether the pid names a live process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _rebind_dead_windows(nodes: list[WindowNode], ctx: RestoreContext) -> int:
    """Bind the saved nodes to the windows that replaced the bound windows.

    An application can map a placeholder window and destroy it. The
    application maps the window that the session saved under the same pid.
    The launch wait binds the placeholder. Each later `[con_id=]` command
    fails with `No matching node.`. The pid that the launch recorded finds
    the replacement window.

    A container can die a short time before the application maps the
    replacement. This function waits for those replacements.

    Args:
        nodes: The saved nodes to bind again.
        ctx: The restore context that holds the registry and the claim set.

    Returns:
        The number of nodes that this function bound again.
    """
    bound: list[tuple[WindowNode, int, int]] = []
    for node in nodes:
        if not ctx.registry.has(node):
            continue
        win_id = ctx.registry.resolve(node)
        pid = ctx.registry.pid(node)
        if win_id and pid:
            bound.append((node, win_id, pid))
    if not bound:
        return 0
    try:
        tree = get_tree()
    except OSError:
        return 0
    live_ids = {
        node.get("id")
        for node in walk_tree(tree)
        if node.get("type") in ("con", "floating_con")
    }
    rebound = 0
    pending: dict[int, list[tuple[WindowNode, int]]] = {}
    for node, win_id, pid in bound:
        if win_id in live_ids:
            continue
        app_id = canonical_app_id(node_app_id(node))
        replacement = window_with_pid(pid, app_id, tree)
        if replacement is None:
            pending.setdefault(pid, []).append((node, win_id))
            continue
        if replacement in ctx.claimed_ids:
            continue
        _rebind_window(node, win_id, pid, replacement, ctx)
        rebound += 1
    return rebound + _await_replacements(pending, ctx)


def _start_materialization(
    nodes: list[WindowNode], ctx: RestoreContext
) -> list[threading.Event]:
    """Start launches for `nodes` and return one completion event per unit."""
    events: list[threading.Event] = []
    for unit in _launch_units(nodes):
        events.append(ctx.registry.submit(unit, partial(_run_launch_unit, unit, ctx)))
    return events


def _materialize(nodes: list[WindowNode], ctx: RestoreContext) -> None:
    """Launch the windows in `nodes`, then wait before anything is placed.

    Windows that were reused from the live tree need no launch. The browser
    group restores alongside the other launches, and placement still waits
    for it: a window that maps while the walk is issuing `split` or `layout`
    can steal focus and reshape the wrong container.

    A window whose container died during the launches is bound to the
    replacement window before anything is placed. Thus the walk does not
    place a container id that is already gone.
    """
    pending = [node for node in nodes if not ctx.registry.has(node)]
    helium = _start_helium_materialization(ctx)
    events = _start_materialization(pending, ctx)
    for event in events:
        event.wait()
    if helium is not None:
        helium.wait()
    _rebind_dead_windows(nodes, ctx)


def _run_helium_unit(ctx: RestoreContext) -> None:
    """Restore the saved browser group and publish each window's id."""
    try:
        restore_helium_group(ctx)
    except Exception:
        log.exception("Helium restore failed")
    finally:
        for idx, node in enumerate(ctx.helium_saved_nodes):
            ctx.registry.record(node, ctx.helium_restored_ids[idx])


def _start_helium_materialization(ctx: RestoreContext) -> threading.Event | None:
    """Start the browser group restore alongside the other launches.

    Returns the event that is set once the group has published its ids, or
    None when there is no saved browser window.
    """
    if ctx.helium_materialized or not ctx.helium_saved_nodes:
        return None
    ctx.helium_materialized = True
    return ctx.registry.submit(
        list(ctx.helium_saved_nodes), partial(_run_helium_unit, ctx)
    )


def _window_workspace_name(win_id: int) -> str | None:
    """Return the name of the workspace holding a live window."""
    try:
        tree = get_tree()
    except OSError:
        return None

    def _find(node: dict, workspace: str | None) -> str | None:
        if node.get("type") == "workspace":
            name = node.get("name")
            workspace = name if isinstance(name, str) else None
        if node.get("id") == win_id:
            return workspace
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            found = _find(child, workspace)
            if found is not None:
                return found
        return None

    return _find(tree, None)


def _focused_depth_in_workspace(name: str, tree: dict | None) -> int | None:
    """Return how many `focus parent` steps reach a workspace root.

    None means the workspace is not in the live tree, so the caller should
    fall back to a best-effort single step.
    """
    if tree is None:
        return None

    def find_workspace(node: dict) -> dict | None:
        """Find the workspace with the given name."""
        if node.get("type") == "workspace" and node.get("name") == name:
            return node
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            found = find_workspace(child)
            if found is not None:
                return found
        return None

    def focused_depth(node: dict, depth: int) -> int | None:
        """Return the depth of the focused node inside this subtree."""
        if node.get("focused"):
            return depth
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            found = focused_depth(child, depth + 1)
            if found is not None:
                return found
        return None

    workspace = find_workspace(tree)
    if workspace is None:
        return None
    depth = focused_depth(workspace, 0)
    # An empty workspace is itself focused, which is already the root.
    return 0 if depth is None else depth


def _focus_workspace_root(name: str, tree: dict | None) -> None:
    """Focus a workspace container so the next window lands at its root.

    Switching to a workspace focuses its last focused child. Without this, a
    window placed after a nested container would be moved inside that
    container instead of beside it. Workspaces cannot be focused by con_id,
    so walk up from the focused child instead.
    """
    depth = _focused_depth_in_workspace(name, tree)
    if depth is None:
        run_command("focus parent")
        return
    for _ in range(depth):
        cmd("focus parent")


def _read_tree(ctx: RestoreContext) -> dict | None:
    """Read the live tree and cache the window placements it holds.

    The arrangement asks the tree two questions per window: how deep the
    focus is, and which workspace a window is on. One read answers both,
    so the walk does not cost an IPC round trip per question.
    """
    try:
        tree = get_tree()
    except OSError:
        ctx.placements = None
        return None
    ctx.placements = _live_window_placements(tree)
    return tree


def _ensure_on_workspace(
    win_id: int, workspace: str | None, ctx: RestoreContext
) -> None:
    """Move a window to the workspace being restored, if it is elsewhere.

    Placement must never depend on which workspace happens to be focused when
    an application maps its window. The caller names the target explicitly.
    """
    if not workspace:
        return
    if ctx.placements is not None:
        current = ctx.placements.get(win_id)
    else:
        current = _window_workspace_name(win_id)
    if current == workspace:
        return
    cmd(_move_to_workspace_cmd(win_id, workspace))
    cmd(_workspace_cmd(workspace))
    if ctx.placements is not None:
        ctx.placements[win_id] = workspace


def _wait_for_scratchpad(win_id: int, deadline: float) -> str | None:
    """Read the workspace until the window is parked or the deadline passes.

    The live tree is the condition. The wait ends when the window reaches the
    scratchpad, leaves the tree, or runs out of time.
    """
    workspace = _window_workspace_name(win_id)
    while workspace not in (SCRATCHPAD_WORKSPACE, None) and time.monotonic() < deadline:
        time.sleep(_SCRATCHPAD_POLL_INTERVAL)
        workspace = _window_workspace_name(win_id)
    return workspace


def _park_in_scratchpad(win_id: int, node: WindowNode, ctx: RestoreContext) -> None:
    """Hide a window in the scratchpad and verify that it left the desktop.

    Every move is followed by a check, so the last move is verified too. A
    window that is no longer in the tree cannot be verified, and that is
    reported rather than counted as a successful park.
    """
    overall_deadline = time.monotonic() + _SCRATCHPAD_PARK_TIMEOUT
    for _attempt in range(_SCRATCHPAD_PARK_ATTEMPTS):
        cmd(f"[con_id={win_id}] move scratchpad")
        attempt_deadline = min(
            overall_deadline,
            time.monotonic() + _SCRATCHPAD_PARK_TIMEOUT / _SCRATCHPAD_PARK_ATTEMPTS,
        )
        workspace = _wait_for_scratchpad(win_id, attempt_deadline)
        if workspace == SCRATCHPAD_WORKSPACE:
            return
        if workspace is None:
            # The window is not in the tree, so the park cannot be verified.
            ctx.add_failure(
                f"{_failure_label(node)}: window vanished before it was parked"
            )
            return
    ctx.add_failure(f"{_failure_label(node)}: still visible after move scratchpad")


def _live_window_placements(tree: dict) -> dict[int, str | None]:
    """Map every live window id to the workspace that holds it."""
    placements: dict[int, str | None] = {}

    def walk(node: dict, workspace: str | None) -> None:
        """Collect window ids with the workspace they sit in."""
        if node.get("type") == "workspace":
            name = node.get("name")
            workspace = name if isinstance(name, str) else None
        if (
            node.get("type") in ("con", "floating_con")
            and is_window_node(node)
            and node.get("id") is not None
        ):
            placements[node["id"]] = workspace
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            walk(child, workspace)

    walk(tree, None)
    return placements


def _placed_window_id(node: WindowNode, ctx: RestoreContext) -> int | None:
    """Return the live id of a saved node that went through materialization."""
    if not ctx.registry.has(node):
        return None
    return ctx.registry.resolve(node)


def _shape_layout(layout: object) -> str:
    """Return a layout name for shape comparison.

    Sway reports "stacking" and i3 reports "stacked" for the same layout. A
    missing layout uses the compositor default, which is a horizontal split.
    """
    name = layout if isinstance(layout, str) and layout else "splith"
    return "stacking" if name == "stacked" else name


def _saved_shape(node: SnapshotNode, ctx: RestoreContext) -> tuple | None:
    """Return the tiled shape of a saved node.

    A window becomes its live id. A container becomes its layout and the
    shape of its tiled children in order. The function returns None when a
    window has no live id, because that shape cannot be compared.

    Args:
        node: The saved node to inspect.
        ctx: The restore context that holds the registry.

    Returns:
        The shape tuple, or None when a window is unresolved.
    """
    if node.get("type") == "window":
        win_id = _placed_window_id(cast(WindowNode, node), ctx)
        return None if win_id is None else ("window", win_id)
    container = cast(ContainerNode | WorkspaceNode, node)
    children: list[tuple] = []
    for child in container.get("nodes", []):
        shape = _saved_shape(child, ctx)
        if shape is None:
            return None
        children.append(shape)
    return ("con", _shape_layout(node.get("layout")), tuple(children))


def _live_shape(node: dict) -> tuple:
    """Return the tiled shape of a live node."""
    if node.get("type") in ("con", "floating_con") and is_window_node(node):
        return ("window", node.get("id"))
    children = tuple(_live_shape(child) for child in node.get("nodes", []))
    return ("con", _shape_layout(node.get("layout")), children)


def _shape_text(shape: tuple) -> str:
    """Return a short readable form of a shape tuple."""
    if shape[0] == "window":
        return str(shape[1])
    children = ", ".join(_shape_text(child) for child in shape[2])
    return f"{shape[1]}({children})"


def _find_live_workspace(tree: dict, name: str) -> dict | None:
    """Return the live workspace with the given name."""

    def find(node: dict) -> dict | None:
        if node.get("type") == "workspace" and node.get("name") == name:
            return node
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            found = find(child)
            if found is not None:
                return found
        return None

    return find(tree)


def _live_workspace_window_ids(workspace: dict) -> set[int]:
    """Return the ids of the windows under a live workspace."""
    return {
        node["id"]
        for node in walk_tree(workspace)
        if node.get("type") in ("con", "floating_con")
        and is_window_node(node)
        and isinstance(node.get("id"), int)
    }


def _return_windows_to_workspace(
    windows: list[tuple[WindowNode, int]], name: str
) -> None:
    """Move repaired windows back when a shape repair cannot finish."""
    for _window, win_id in windows:
        cmd(_move_to_workspace_cmd(win_id, name))
    cmd(_workspace_cmd(name))


def _prune_empty_containers(workspace_name: str) -> None:
    """Remove empty containers that a move left in a workspace.

    i3 keeps an empty split container after its last window moves out. A
    rebuild would then place the windows inside that container again, and
    the saved shape would not match. Only containers with no windows are
    removed.

    Args:
        workspace_name: The live workspace to clean.
    """
    try:
        tree = get_tree()
    except OSError:
        return
    workspace = _find_live_workspace(tree, workspace_name)
    if workspace is None:
        return
    empty: list[tuple[int, int]] = []

    def collect(node: dict, depth: int) -> None:
        """Collect empty containers with their depth."""
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            if (
                child.get("type") in ("con", "floating_con")
                and isinstance(child.get("id"), int)
                and _count_windows(child) == 0
            ):
                empty.append((depth, child["id"]))
            collect(child, depth + 1)

    collect(workspace, 0)
    for _depth, win_id in sorted(empty, reverse=True):
        cmd(f"[con_id={win_id}] kill")


def _repair_workspace_shape(
    workspace: WorkspaceNode,
    expected: tuple,
    actual: tuple,
    live: dict,
    ctx: RestoreContext,
) -> bool:
    """Rebuild one workspace with the arrangement walk after shape drift.

    The saved windows move to the staging workspace first. The arrangement
    walk then rebuilds the saved container shape from a known root. The
    repair is verified against the live tree. A repair that cannot run safely
    records a precise failure and changes nothing.

    Args:
        workspace: The saved workspace to repair.
        expected: The saved shape.
        actual: The live shape that differed.
        live: The live workspace that holds the drift.
        ctx: The restore context for this run.

    Returns:
        True when the workspace shape matches the saved shape again.
    """
    name = workspace.get("name")
    if not isinstance(name, str) or not name:
        return False
    label = f"workspace {name!r}"
    windows: list[tuple[WindowNode, int]] = []
    for window in _iter_windows(workspace):
        win_id = _placed_window_id(window, ctx)
        if win_id is None:
            ctx.add_failure(
                f"{label}: container shape cannot be repaired because saved "
                f"window {_failure_label(window)!r} has no live window id"
            )
            return False
        windows.append((window, win_id))
    ids = [win_id for _window, win_id in windows]
    duplicates = sorted({win_id for win_id in ids if ids.count(win_id) > 1})
    if duplicates:
        duplicated_labels = [
            _failure_label(window) for window, win_id in windows if win_id in duplicates
        ]
        ctx.add_failure(
            f"{label}: container shape cannot be repaired because saved windows "
            f"{', '.join(repr(name) for name in duplicated_labels)} all resolve "
            f"to live window id(s) {duplicates}"
        )
        return False
    live_ids = _live_workspace_window_ids(live)
    expected_ids = set(ids)
    extra = sorted(live_ids - expected_ids)
    missing = sorted(expected_ids - live_ids)
    if extra or missing:
        details = []
        if extra:
            details.append(f"unrelated live window(s) {extra}")
        if missing:
            details.append(f"missing window(s) {missing}")
        ctx.add_failure(
            f"{label}: container shape/order differs and cannot be repaired "
            f"safely because of {', '.join(details)}"
        )
        return False

    log.info(
        "Repairing the container shape of %s: %s -> %s",
        label,
        _shape_text(actual),
        _shape_text(expected),
    )
    if not cmd(_workspace_cmd(RESTORE_STAGING_WORKSPACE)):
        ctx.add_failure(
            f"{label}: could not focus the staging workspace to repair "
            "the container shape"
        )
        return False
    for window, win_id in windows:
        if not cmd(_move_to_workspace_cmd(win_id, RESTORE_STAGING_WORKSPACE)):
            ctx.add_failure(
                f"{label}: could not move {_failure_label(window)} to the "
                "staging workspace to repair the container shape"
            )
            _return_windows_to_workspace(windows, name)
            return False
    # i3 keeps an empty split container after its last window leaves. Remove
    # those containers so the walk rebuilds the saved shape at the root.
    _prune_empty_containers(name)
    repaired = False
    try:
        _restore_node(workspace, ctx)
        try:
            after_tree = get_tree()
        except OSError as exc:
            ctx.add_failure(f"{label}: container shape could not be verified: {exc}")
            return False
        after_live = _find_live_workspace(after_tree, name)
        if after_live is None:
            ctx.add_failure(f"{label}: workspace is missing after the shape repair")
            return False
        after = _live_shape(after_live)
        if after != expected:
            ctx.add_failure(
                f"{label}: container shape/order is still {_shape_text(after)}, "
                f"expected {_shape_text(expected)}"
            )
            return False
        ctx.placements = _live_window_placements(after_tree)
        repaired = True
        return True
    except Exception as exc:
        log.exception("Container shape repair failed for %s", label)
        ctx.add_failure(f"{label}: container shape repair failed: {exc}")
        return False
    finally:
        if not repaired:
            _return_windows_to_workspace(windows, name)


def _reconcile_container_shapes(
    workspaces: list[WorkspaceNode], ctx: RestoreContext, *, tree: dict | None = None
) -> None:
    """Verify and repair the saved container shape of every workspace.

    Placement and order can drift after the arrangement walk. A workspace
    with a different shape is rebuilt with the same walk that arranged it.
    A repair that cannot run safely is reported and the live tree is left as
    it was.

    Args:
        workspaces: The saved workspaces of this restore.
        ctx: The restore context for this run.
        tree: A live tree that the caller read already, or None to read one.
    """
    if tree is None:
        try:
            tree = get_tree()
        except OSError:
            return
    repaired = 0
    for workspace in workspaces:
        name = workspace.get("name")
        if not isinstance(name, str) or not name:
            continue
        live = _find_live_workspace(tree, name)
        if live is None:
            continue
        expected = _saved_shape(workspace, ctx)
        if expected is None:
            continue
        actual = _live_shape(live)
        if actual == expected:
            continue
        try:
            repaired_ok = _repair_workspace_shape(
                workspace, expected, actual, live, ctx
            )
        except Exception as exc:
            log.exception("Container shape repair raised for workspace %r", name)
            ctx.add_failure(f"workspace {name!r}: container shape repair failed: {exc}")
            continue
        if repaired_ok:
            repaired += 1
    if repaired:
        log.info("Repaired the container shape of %d workspace(s)", repaired)
        _focus_staging(ctx)


def _reconcile_placements(
    workspaces: list[WorkspaceNode],
    hidden_scratchpad: list[ScratchpadNode],
    ctx: RestoreContext,
) -> None:
    """Move restored windows that drifted back to where they were saved.

    Placement is asserted during the walk, but an application can move its
    own window afterwards, and a window can map after its workspace was
    arranged. One pass over the live tree repairs those windows by con id
    and verifies the repair, so a partly healed session converges instead of
    reporting success with windows in the wrong place.

    The pass also binds a saved node again when its container died. An
    application can replace its window at any time. The window that is in
    the tree is the window that the pass must put back. If the pass does not
    bind the node again, the saved window is reported as missing. The
    replacement window stays on a different workspace. The rebind runs
    before the pass reads the placements. Thus the pass judges the window
    that is in the tree.
    """
    saved_windows = [
        window for workspace in workspaces for window in _iter_windows(workspace)
    ]
    saved_windows.extend(
        window for node in hidden_scratchpad for window in _iter_windows(node)
    )
    _rebind_dead_windows(saved_windows, ctx)
    try:
        tree = get_tree()
    except OSError:
        ctx.placements = None
        return
    # The reconcile pass works from a fresh tree, so the cached
    # placements have to match it.
    ctx.placements = placements = _live_window_placements(tree)

    moved: dict[int, tuple[WindowNode, str]] = {}
    for workspace in workspaces:
        name = workspace.get("name")
        if not isinstance(name, str):
            continue
        for node in _iter_windows(workspace):
            win_id = _placed_window_id(node, ctx)
            if win_id is None:
                continue
            if win_id not in placements:
                _record_missing(ctx, node)
                continue
            if placements[win_id] == name:
                continue
            _ensure_on_workspace(win_id, name, ctx)
            moved[win_id] = (node, name)

    for hidden_node in hidden_scratchpad:
        for window in _iter_windows(hidden_node):
            win_id = _placed_window_id(window, ctx)
            if win_id is None:
                continue
            if win_id not in placements:
                _record_missing(ctx, window)
                continue
            if placements[win_id] == SCRATCHPAD_WORKSPACE:
                continue
            _park_in_scratchpad(win_id, window, ctx)

    if moved:
        try:
            after_tree = get_tree()
        except OSError:
            after_tree = None
        if after_tree is not None:
            after = _live_window_placements(after_tree)
            for win_id, (node, name) in moved.items():
                if win_id not in after:
                    # The window closed after the move. Whatever was lost is
                    # already reported as missing or failed.
                    continue
                if after[win_id] != name:
                    ctx.add_failure(
                        f"{_failure_label(node)}: still on workspace "
                        f"{after[win_id]!r}, expected {name!r}"
                    )
            log.info("Reconciled %d misplaced window(s)", len(moved))
    else:
        after_tree = tree

    # The workspace shape is checked after the moves, so the shape pass sees
    # the windows on the workspaces that the snapshot names.
    if after_tree is not None:
        _reconcile_container_shapes(workspaces, ctx, tree=after_tree)


def _app_settle(node: WindowNode) -> float:
    """Return the settle time of the application that owns the node.

    Returns:
        The time in seconds that a mapped window of this application must
        stay in the tree before the launch wait accepts it.
    """
    profile = APP_PROFILES.get(canonical_app_id(node_app_id(node)), DEFAULT_APP_PROFILE)
    return float(profile["settle"])


def _young_windows(placed: list[tuple[WindowNode, int]], ctx: RestoreContext) -> bool:
    """Report whether a placed window was bound recently.

    An application can replace a window a short time after it maps the
    window. A young window is given one settle time before the restore
    asserts the placement. Thus the restore sees the replacement. A
    replacement that maps later than that is reported as missing, and a
    later restore converges on it.

    A window that the restore adopted is not young. Its application is past
    the time when it can replace the window.

    Args:
        placed: The saved nodes and the ids of their live windows.
        ctx: The restore context that holds the registry.

    Returns:
        True when a placed window is still young.
    """
    for node, _win_id in placed:
        age = ctx.registry.age(node)
        if age is None:
            continue
        if age < _app_settle(node):
            return True
    return False


def _await_stable_placements(
    workspaces: list[WorkspaceNode],
    hidden_scratchpad: list[ScratchpadNode],
    ctx: RestoreContext,
) -> None:
    """Wait until the containers of the restored windows do not change.

    An application can replace the window that the walk placed. A placement
    that the restore asserts before the replacement can be wrong. This
    function reads the live ids of the placed windows repeatedly. It stops
    when two reads agree and when no window is young.

    The wait has a deadline. The wait stops immediately when the restore
    placed no window. The caller keeps the focus on the staging workspace.
    Thus a window that maps during the wait can be recovered from there.

    Args:
        workspaces: The saved workspaces of this restore.
        hidden_scratchpad: The saved scratchpad entries of this restore.
        ctx: The restore context that holds the registry.
    """
    placed = [
        (node, win_id)
        for node, _workspace, _floating in _saved_window_targets(
            workspaces, hidden_scratchpad
        )
        if (win_id := _placed_window_id(node, ctx)) is not None
    ]
    if not placed:
        return
    deadline = time.monotonic() + _PLACEMENT_SETTLE_TIMEOUT
    previous: tuple[int, ...] | None = None
    while True:
        try:
            tree = get_tree()
        except OSError:
            return
        live_ids = {
            node.get("id")
            for node in walk_tree(tree)
            if node.get("type") in ("con", "floating_con")
        }
        state = tuple(win_id for _node, win_id in placed if win_id in live_ids)
        if (
            previous is not None
            and state == previous
            and not _young_windows(placed, ctx)
        ):
            return
        previous = state
        if time.monotonic() >= deadline:
            return
        time.sleep(_GEOMETRY_POLL_INTERVAL)


def _saved_window_targets(
    workspaces: list[WorkspaceNode], hidden_scratchpad: list[ScratchpadNode]
) -> list[tuple[WindowNode, str | None, bool]]:
    """Return every saved window with its target workspace and float state."""
    targets: list[tuple[WindowNode, str | None, bool]] = []

    def collect(node: SnapshotNode, workspace: str | None, floating: bool) -> None:
        """Collect windows under a saved node, tracking float membership."""
        if node.get("type") == "window":
            targets.append((cast(WindowNode, node), workspace, floating))
            return
        container = cast(ContainerNode | WorkspaceNode, node)
        for child in container.get("nodes", []):
            collect(child, workspace, floating)
        for child in container.get("floating_nodes", []):
            collect(child, workspace, True)

    for workspace in workspaces:
        name = workspace.get("name")
        if isinstance(name, str):
            collect(workspace, name, False)
    for node in hidden_scratchpad:
        collect(node, None, True)
    return targets


def _staging_workspace_names() -> list[str]:
    """Return the staging workspaces that are still in the live tree."""
    try:
        tree = get_tree()
    except OSError:
        return []
    return [
        node["name"]
        for node in walk_tree(tree)
        if node.get("type") == "workspace" and node.get("name") in STAGING_WORKSPACES
    ]


def _remove_empty_staging_workspaces(names: list[str], destination: str) -> None:
    """Remove empty staging workspaces that sit on another output.

    An empty workspace disappears only when its own output loses focus. The
    destination can be on a different output, so each empty staging
    workspace is focused and moved to the destination output first. A
    staging workspace that holds windows is left in place.

    Args:
        names: The staging workspace names that remain.
        destination: The workspace that the restore finishes on.
    """
    try:
        tree = get_tree()
    except OSError:
        return
    by_name = {
        node["name"]: node
        for node in walk_tree(tree)
        if node.get("type") == "workspace" and node.get("name") in names
    }
    destination_output = _workspace_output_name(tree, destination)
    for name in names:
        workspace = by_name.get(name)
        if workspace is None:
            continue
        if _count_windows(workspace):
            continue
        cmd(_workspace_cmd(name))
        if destination_output:
            cmd(f"move workspace to output {_quote_token(destination_output)}")


def _place_recovered_window(
    node: WindowNode,
    win_id: int,
    workspace: str | None,
    floating: bool,
    ctx: RestoreContext,
) -> None:
    """Place a window that mapped after its launch wait gave up."""
    if workspace is None:
        _restore_hidden_scratchpad(node, ctx)
        return
    previous = ctx.current_workspace
    ctx.current_workspace = workspace
    try:
        if floating:
            _restore_floating(node, ctx)
        else:
            _restore_node(node, ctx)
    finally:
        ctx.current_workspace = previous


def _late_window_candidates(
    tree: dict, placements: dict[int, str | None], workspaces: list[WorkspaceNode]
) -> tuple[list[dict], list[tuple[dict, str | None]]]:
    """Return the live windows the recovery pass has to consider.

    Windows still on a staging workspace and windows already on a restored
    workspace are both candidates: the geometry correction briefly focuses a
    restored workspace, so a window that maps during that short interval can
    land there instead of on staging. Only the staging ones are swept at the
    end, so an unrelated window on a restored workspace is left alone.

    Args:
        tree: The live tree to read.
        placements: Each live window id and the workspace holding it.
        workspaces: The saved workspaces being restored.

    Returns:
        The live staging windows and every candidate with the workspace it
        currently sits on.
    """
    windows = {node["id"]: node for node in _live_window_nodes(tree)}
    target_names = {
        workspace["name"]
        for workspace in workspaces
        if isinstance(workspace.get("name"), str)
    }
    staged: list[dict] = []
    candidates: list[tuple[dict, str | None]] = []
    for win_id, workspace in placements.items():
        live = windows.get(win_id)
        if live is None:
            continue
        if workspace in STAGING_WORKSPACES:
            staged.append(live)
            candidates.append((live, workspace))
        elif workspace in target_names:
            candidates.append((live, workspace))
    return staged, candidates


def _recover_late_windows(
    workspaces: list[WorkspaceNode],
    hidden_scratchpad: list[ScratchpadNode],
    ctx: RestoreContext,
) -> int:
    """Adopt windows that mapped after their launch wait timed out.

    A slow application can create its window after the wait has already
    reported it missing. The window still belongs to this restore, so it is
    matched to its saved node, placed, and removed from the missing list.
    A window is only matched when its pid or its exact title identifies it
    as well, so one window of an application cannot stand in for another.

    Staging workspaces and the restored workspaces are both searched. The
    geometry correction briefly focuses a restored workspace, so a window
    that maps during that short interval can land there instead of on
    staging. Unmatched windows on restored workspaces are left alone; only
    unmatched staging windows are reported and moved out of the way.
    """
    # The recovery pass works from a fresh tree, so the cached placements
    # have to match it: `_read_tree` refreshes them from the same read.
    tree = _read_tree(ctx)
    placements = ctx.placements
    if tree is None or placements is None:
        return 0
    staged, candidates = _late_window_candidates(tree, placements, workspaces)
    if not candidates:
        return 0

    targets = _saved_window_targets(workspaces, hidden_scratchpad)
    pending = [
        target
        for target in targets
        if _placed_window_id(target[0], ctx) not in placements
    ]
    associated = {
        placed_id
        for node, _workspace, _floating in targets
        if (placed_id := _placed_window_id(node, ctx)) is not None
    }

    used: set[int] = set()
    live_pids: dict[int, int] = {}
    recovered = 0
    for live, live_workspace in candidates:
        win_id = live["id"]
        if win_id in ctx.claimed_ids or win_id in associated:
            continue
        match: tuple[WindowNode, str | None, bool] | None = None
        for target in pending:
            node = target[0]
            if id(node) in used:
                continue
            if not _same_app_identity(live, node):
                continue
            # A hidden window belongs in the scratchpad, not on a restored
            # workspace. A visible window on one of those workspaces cannot
            # stand in for it.
            if target[1] is None and live_workspace not in STAGING_WORKSPACES:
                continue
            # The pid or the exact title has to identify the window too.
            # App identity alone would let one window of an application
            # stand in for another one.
            if win_id not in live_pids:
                live_pids[win_id] = node_pid(live)
            if not _same_saved_window(live, node, live_pids[win_id]):
                continue
            match = target
            break
        if match is None:
            continue
        node, workspace, floating = match
        used.add(id(node))
        associated.add(win_id)
        ctx.claimed_ids.add(win_id)
        ctx.registry.adopt(node, win_id)
        ctx.discard_missing(_failure_label(node))
        try:
            _place_recovered_window(node, win_id, workspace, floating, ctx)
        except Exception as exc:
            log.exception("Failed to place recovered %s", _failure_label(node))
            ctx.add_failure(f"{_failure_label(node)}: {exc}")
        recovered += 1
        log.info("Recovered late window %s for %s", win_id, _failure_label(node))

    fallback = next(
        (
            workspace["name"]
            for workspace in workspaces
            if isinstance(workspace.get("name"), str)
        ),
        "1",
    )
    for live in staged:
        win_id = live["id"]
        if win_id in associated:
            continue
        label = str(live.get("name") or node_app_id(live) or win_id)
        ctx.add_failure(f"{label}: restored window did not match a saved window")
        _ensure_on_workspace(win_id, fallback, ctx)

    if recovered:
        log.info("Recovered %d late window(s)", recovered)
    return recovered


def _finish_staging(
    workspaces: list[WorkspaceNode],
    hidden_scratchpad: list[ScratchpadNode],
    ctx: RestoreContext,
    destination: str,
) -> bool:
    """Leave the staging workspaces and sweep anything that mapped late.

    Visible windows are focused back onto staging before the sweep, so a
    window that maps while it is running lands on the staging workspace and
    is found there instead of on the destination. The sweep runs before the
    switch to the destination.

    The restored windows are first given time to stop the changes to the
    containers. An application can replace a placed window a short time
    after the walk places it. The passes that follow assert the placement of
    the window that is in the tree. They run on each restore. A staging
    workspace that is already empty is not a cause to skip the last
    assertion.
    """
    # `_iter_windows` is a generator, so `any` has to see the windows it
    # yields rather than the (always truthy) generator objects themselves.
    if any(list(_iter_windows(workspace)) for workspace in workspaces):
        _focus_staging(ctx)
    _await_stable_placements(workspaces, hidden_scratchpad, ctx)
    # The reconciliation runs before the recovery. A window whose container
    # died is bound to the replacement first. Thus the sweep does not report
    # it as a window that matches no saved window.
    _reconcile_placements(workspaces, hidden_scratchpad, ctx)
    _recover_late_windows(workspaces, hidden_scratchpad, ctx)
    focused = cmd(_workspace_cmd(destination))
    if not focused:
        ctx.add_failure(f"could not focus destination workspace {destination!r}")
    remaining = _staging_workspace_names()
    if remaining:
        # The destination can be on another output. An empty staging
        # workspace on the old output would survive the focus switch, so it
        # is moved to the destination output and removed there.
        _remove_empty_staging_workspaces(remaining, destination)
        focused = cmd(_workspace_cmd(destination))
        remaining = _staging_workspace_names()
    if remaining:
        ctx.add_failure(f"staging workspace not removed: {', '.join(remaining)}")
    return focused


def has_restorable_content(*, settings: Settings | None = None) -> bool:
    """Report whether the saved session contains anything worth restoring.

    Backs the login prompt, which stays hidden when restore would be a
    no-op. Missing, unreadable, and invalid state files count as empty.
    So does a hidden_scratchpad whose windows all respawn on demand.

    Args:
        settings: The backend and paths for this run. The current
            environment is read when it is omitted.
    """
    settings = settings or Settings.from_environment()
    state_file = settings.paths.state_file
    if not state_file.exists():
        return False

    try:
        with open(state_file, encoding="utf-8") as f:
            payload = json.load(f)
        workspaces, hidden_scratchpad, background_apps, _ = _normalise_restore_payload(
            payload
        )
    except (
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        StateValidationError,
    ) as exc:
        log.warning("Session file %s not restorable: %s", state_file, exc)
        return False

    restorable_scratchpad = [
        window
        for node in hidden_scratchpad
        for window in _iter_windows(node)
        if not handler_for(node_app_id(window)).on_demand
    ]
    return bool(workspaces or restorable_scratchpad or background_apps)


def _output_contains(out: Mapping[str, Any], x: int, y: int) -> bool:
    """Report whether a point lies inside an output rect."""
    ox = _rect_number(out, "x", 0)
    oy = _rect_number(out, "y", 0)
    ow = _rect_number(out, "width", 0)
    oh = _rect_number(out, "height", 0)
    return ox <= x < ox + ow and oy <= y < oy + oh


def _active_output_rects(tree: dict) -> list[dict]:
    """Return the rects of the active outputs.

    i3 omits the ``active`` field. A missing field counts as active, because
    the output is in the tree.
    """
    rects = []
    for out in tree.get("nodes", []):
        if out.get("type") != "output" or out.get("name") == "__i3":
            continue
        if out.get("active") is False:
            continue
        rect = out.get("rect")
        if isinstance(rect, dict) and rect.get("width") and rect.get("height"):
            rects.append(rect)
    return rects


def _active_output_names(tree: dict) -> list[str]:
    """Return the names of the active outputs.

    i3 omits the ``active`` field. A missing field counts as active.
    """
    names: list[str] = []
    for out in tree.get("nodes", []):
        if out.get("type") != "output" or out.get("name") == "__i3":
            continue
        if out.get("active") is False:
            continue
        name = out.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _workspace_output_name(tree: dict, workspace_name: str) -> str | None:
    """Return the name of the output that holds a workspace."""

    def find(node: dict, output: str | None) -> str | None:
        """Track the enclosing output while searching for a workspace."""
        if node.get("type") == "output":
            name = node.get("name")
            output = name if isinstance(name, str) else None
        if node.get("type") == "workspace" and node.get("name") == workspace_name:
            return output
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            found = find(child, output)
            if found is not None:
                return found
        return None

    return find(tree, None)


def _focus_workspace(name: str, ctx: RestoreContext) -> bool:
    """Focus or create a workspace and verify that it exists.

    A ``move workspace to output`` command acts on the focused workspace. If
    the focus command failed, the move would relocate the wrong workspace.
    The caller must not issue a focus-relative move unless this check passes.

    Args:
        name: The workspace name.
        ctx: The restore context that collects failures.

    Returns:
        True when the named workspace is focused and live.
    """
    try:
        focused = cmd(_workspace_cmd(name))
    except OSError as exc:
        log.exception("Failed to focus workspace %r", name)
        ctx.add_failure(f"workspace {name!r}: could not focus or create it: {exc}")
        return False
    if not focused:
        ctx.add_failure(f"workspace {name!r}: could not focus or create it")
        return False
    tree = _read_tree(ctx)
    if tree is None:
        ctx.add_failure(
            f"workspace {name!r}: could not verify it after the focus command"
        )
        return False
    if _find_live_workspace(tree, name) is None:
        ctx.add_failure(
            f"workspace {name!r}: the focus command did not create the workspace"
        )
        return False
    return True


def _restore_workspace_output(workspace: WorkspaceNode, ctx: RestoreContext) -> bool:
    """Move a restored workspace to its saved output when that output is live.

    A saved output can be absent after a monitor change. The workspace then
    stays on its current output and the caller gets a warning that names the
    workspace and the missing output.

    The move is relative to the focused workspace. The named workspace is
    focused and verified first, so a failed focus cannot move a different
    workspace. The result is checked against the live tree.

    Args:
        workspace: The saved workspace to move.
        ctx: The restore context for this run.

    Returns:
        True when the workspace was moved.
    """
    name = workspace.get("name")
    output = workspace.get("output")
    if not isinstance(name, str) or not name:
        return False
    if not isinstance(output, str) or not output:
        return False
    try:
        tree = get_tree()
    except OSError as exc:
        log.warning(
            "Cannot check the saved output %r for workspace %r: %s. "
            "Leaving the workspace on its current output.",
            output,
            name,
            exc,
        )
        return False
    active = _active_output_names(tree)
    if output not in active:
        current = _workspace_output_name(tree, name)
        log.warning(
            "Saved output %r for workspace %r is not active "
            "(active outputs: %s). Leaving the workspace on output %r.",
            output,
            name,
            ", ".join(active) or "none",
            current,
        )
        return False
    if not _focus_workspace(name, ctx):
        return False
    if not cmd(f"move workspace to output {_quote_token(output)}"):
        ctx.add_failure(
            f"workspace {name!r}: could not move to saved output {output!r}"
        )
        return False
    after_tree = _read_tree(ctx)
    if after_tree is None:
        ctx.add_failure(
            f"workspace {name!r}: could not verify the move to output {output!r}"
        )
        return False
    actual = _workspace_output_name(after_tree, name)
    if actual != output:
        ctx.add_failure(
            f"workspace {name!r}: is on output {actual!r} after the move, "
            f"expected {output!r}"
        )
        return False
    log.info("Moved workspace %r to saved output %r", name, output)
    return True


def _output_rect_for(
    tree: dict, rect: Mapping[str, Any], workspace_name: str | None
) -> dict | None:
    """Pick the output that a saved floating rect should use.

    The output that holds the workspace wins. A restore can leave a
    workspace on another output when its saved output is absent, and the
    floating rect must then stay on that output. When the workspace is not
    in the tree, the output that holds the rect centre is used. When the
    rect sits outside every output, the first output is used.
    """
    outputs = _active_output_rects(tree)
    if not outputs:
        return None

    if workspace_name:
        for ws in walk_tree(tree):
            if ws.get("type") != "workspace" or ws.get("name") != workspace_name:
                continue
            ws_rect = ws.get("rect")
            if isinstance(ws_rect, dict):
                wx = _rect_number(ws_rect, "x", 0)
                wy = _rect_number(ws_rect, "y", 0)
                for out in outputs:
                    if _output_contains(out, wx, wy):
                        return out
            break

    x = _rect_number(rect, "x", 0)
    y = _rect_number(rect, "y", 0)
    w = _rect_number(rect, "width", DEFAULT_WINDOW_WIDTH)
    h = _rect_number(rect, "height", DEFAULT_WINDOW_HEIGHT)
    for out in outputs:
        if _output_contains(out, x + w // 2, y + h // 2):
            return out
    return outputs[0]


def _clamp_rect_to_output(
    rect: Mapping[str, Any], workspace_name: str | None, tree: dict | None = None
) -> dict:
    """Clamp the floating rect to stay fully inside the output when off-screen.

    Saved rects are output-absolute (for example, workspace 1 content can
    start at 4,28 after bars and gaps). Clamping therefore happens in output
    coordinates. On Sway, `_apply_geometry` converts the result to
    workspace-relative coordinates because `move position` anchors on the
    workspace content origin. i3's `move position` is already
    output-absolute, so the clamped rect is used as-is.

    Args:
        rect: Floating rect with x, y, width, and height.
        workspace_name: Workspace the rect belongs to. It names the output
            to clamp against when the rect itself sits outside every
            output.
        tree: The live tree to clamp against. It is read when it is not
            given, so a caller that already holds one does not pay for a
            second round trip.

    Returns:
        A complete rect: clamped to the output when clamping is possible,
        and the rect as given otherwise.
    """
    try:
        if tree is None:
            tree = get_tree()
        target_rect = _output_rect_for(tree, rect, workspace_name)
        if not target_rect:
            target_rect = {"x": 0, "y": 0, "width": 1920, "height": 1080}
        x = _rect_number(rect, "x", 0)
        y = _rect_number(rect, "y", 0)
        w = _rect_number(rect, "width", DEFAULT_WINDOW_WIDTH)
        h = _rect_number(rect, "height", DEFAULT_WINDOW_HEIGHT)
        max_x = (
            _rect_number(target_rect, "x", 0)
            + _rect_number(target_rect, "width", 1920)
            - w
        )
        max_y = (
            _rect_number(target_rect, "y", 0)
            + _rect_number(target_rect, "height", 1080)
            - h
        )
        clamped_x = max(_rect_number(target_rect, "x", 0), min(x, max_x))
        clamped_y = max(_rect_number(target_rect, "y", 0), min(y, max_y))
        if clamped_x != x or clamped_y != y:
            log.info(
                "Clamped floating rect %s -> (%d,%d) to fit output %s",
                rect,
                clamped_x,
                clamped_y,
                target_rect,
            )
            return {"x": clamped_x, "y": clamped_y, "width": w, "height": h}
        return dict(rect)
    except OSError:
        # The compositor is unreachable, so the rect is used as saved.
        return dict(rect)


def _workspace_origin(workspace_name: str | None, *, backend: str) -> tuple[int, int]:
    """Return the top-left of a workspace in output coordinates.

    Fall back to (0, 0) when the workspace cannot be found or does not
    exist yet. i3's `move position` is already output-absolute, so it
    always uses (0, 0).

    Args:
        workspace_name: Name of the workspace to locate, or None.
        backend: The compositor backend, ``"i3"`` or ``"sway"``.

    Returns:
        The (x, y) origin, or (0, 0) when the workspace cannot be
        found.
    """
    if not workspace_name or backend == "i3":
        return (0, 0)
    try:
        tree = get_tree()
    except OSError:
        return (0, 0)
    for ws in walk_tree(tree):
        if ws.get("type") == "workspace" and ws.get("name") == workspace_name:
            rect = ws.get("rect", {})
            try:
                return (int(rect.get("x", 0)), int(rect.get("y", 0)))
            except (ValueError, TypeError):
                return (0, 0)
    return (0, 0)


def _live_deco_height(win_id: int) -> int:
    """Return the live titlebar height of a window, or 0 for border styles
    without one.

    With `border normal`, `move position` anchors on the decoration
    top-left, so the content lands exactly on the saved position only when
    this height is subtracted from the target y. Pixel borders report a
    zero-height deco_rect and are unaffected.

    Args:
        win_id: Sway container id of the window to inspect.

    Returns:
        The decoration height, or 0 when the window has no titlebar or
        cannot be found.
    """
    try:
        tree = get_tree()
    except OSError:
        return 0

    def _find(node: dict) -> dict | None:
        """Find a node by container id, depth-first."""
        if node.get("id") == win_id:
            return node
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            found = _find(child)
            if found is not None:
                return found
        return None

    try:
        node = _find(tree)
        if not node:
            return 0
        return int(node.get("deco_rect", {}).get("height", 0) or 0)
    except (ValueError, TypeError, AttributeError):
        return 0


def _apply_sway_geometry(
    win_id: int, rect: Mapping[str, Any], workspace_name: str | None, *, backend: str
) -> None:
    """Apply a saved rect to a floating Sway window.

    Sway anchors `move position` on the decoration and budgets the titlebar
    inside the height passed to `resize set`. Add the measured decoration
    height back so the saved content rect is restored exactly. The height is
    measured from the tree at apply time, so a correction sees the window as
    it is now rather than as it was when the restore last read the tree.

    Args:
        win_id: Sway container id of the window.
        rect: The saved rect, already clamped to an output.
        workspace_name: The workspace the window is on, used to turn the
            output-absolute rect into Sway's workspace-relative one.
        backend: The compositor backend, ``"i3"`` or ``"sway"``.
    """
    deco_height = _live_deco_height(win_id)
    width = _rect_number(rect, "width", DEFAULT_WINDOW_WIDTH)
    height = _rect_number(rect, "height", DEFAULT_WINDOW_HEIGHT) + deco_height
    # Resize before moving: growing the window can shift its position, so
    # the move must come last.
    cmd(f"[con_id={win_id}] resize set width {width} px height {height} px")
    origin_x, origin_y = _workspace_origin(workspace_name, backend=backend)
    x = _rect_number(rect, "x", 0) - origin_x
    y = _rect_number(rect, "y", 0) - origin_y - deco_height
    cmd(f"[con_id={win_id}] move position {x} {y}")


def _apply_i3_geometry(win_id: int, rect: Mapping[str, Any]) -> None:
    """Apply a clamped rect to a floating i3 window.

    i3 takes `move position` as output-absolute. The requested height covers
    the frame, so no titlebar offset is added.
    """
    width = _rect_number(rect, "width", DEFAULT_WINDOW_WIDTH)
    height = _rect_number(rect, "height", DEFAULT_WINDOW_HEIGHT)
    cmd(f"[con_id={win_id}] resize set width {width} px height {height} px")
    x = _rect_number(rect, "x", 0)
    y = _rect_number(rect, "y", 0)
    cmd(f"[con_id={win_id}] move position {x} {y}")


def _apply_geometry(
    win_id: int, rect: Mapping[str, Any], workspace_name: str | None, *, backend: str
) -> None:
    """Apply saved geometry to a window, clamped to its output."""
    rect = _clamp_rect_to_output(rect, workspace_name)

    if backend == "i3":
        _apply_i3_geometry(win_id, rect)
        return

    # Windows are launched and mapped before the walk places them, and the
    # app-matched waits hold the window until it settles, so the geometry
    # can be applied during the walk. A later verification pass catches an
    # application that overrides its size after this request.
    _apply_sway_geometry(win_id, rect, workspace_name, backend=backend)


def _live_rects(tree: dict) -> dict[int, dict]:
    """Map every live container id to the rect it occupies."""
    return {
        node["id"]: node["rect"]
        for node in walk_tree(tree)
        if isinstance(node.get("id"), int) and isinstance(node.get("rect"), dict)
    }


def _i3_frame_margins(node: dict) -> tuple[dict[str, int] | None, str | None]:
    """Return the frame margins around an i3 client area.

    i3 reports the frame in `rect` and the client area in `window_rect`.
    The margins are the space between the two on each side. Return None
    and a reason when the data is missing or inconsistent.
    """
    frame = node.get("rect")
    window = node.get("window_rect")
    if not isinstance(frame, dict):
        return None, "i3 did not expose rect"
    if not isinstance(window, dict):
        return None, "i3 did not expose window_rect"
    left = _rect_value(window, "x")
    top = _rect_value(window, "y")
    width = _rect_value(window, "width")
    height = _rect_value(window, "height")
    if left is None or top is None or width is None or height is None:
        return None, "i3 window_rect is incomplete"
    frame_width = _rect_value(frame, "width")
    frame_height = _rect_value(frame, "height")
    if frame_width is None or frame_height is None:
        return None, "i3 rect is incomplete"
    right = frame_width - left - width
    bottom = frame_height - top - height
    if min(left, top, right, bottom) < 0:
        return None, "i3 window_rect margins are negative"
    return {"left": left, "top": top, "right": right, "bottom": bottom}, None


def _i3_client_rect(node: dict) -> dict | None:
    """Derive an absolute client rect from an i3 frame rect.

    i3 puts the frame in `rect` and the client area in `window_rect`. The
    client rect is relative to the frame. Return None when either rect is
    missing, so the caller can report the limit instead of guessing.
    """
    margins, _reason = _i3_frame_margins(node)
    if margins is None:
        return None
    frame = node["rect"]
    window = node["window_rect"]
    return {
        "x": _rect_number(frame, "x", 0) + margins["left"],
        "y": _rect_number(frame, "y", 0) + margins["top"],
        "width": _rect_number(window, "width", DEFAULT_WINDOW_WIDTH),
        "height": _rect_number(window, "height", DEFAULT_WINDOW_HEIGHT),
    }


def _i3_expected_client_rect(
    frame: Mapping[str, Any], live: dict
) -> tuple[dict | None, str | None]:
    """Convert a saved i3 frame rect into the client rect to compare.

    Use the frame margins of the live window. The saved frame and the live
    client rect then use the same decoration offsets. Return the rect and
    None on success, or None and a reason when the live data is unusable.
    """
    margins, reason = _i3_frame_margins(live)
    if margins is None:
        return None, reason
    return (
        {
            "x": _rect_number(frame, "x", 0) + margins["left"],
            "y": _rect_number(frame, "y", 0) + margins["top"],
            "width": _rect_number(frame, "width", DEFAULT_WINDOW_WIDTH)
            - margins["left"]
            - margins["right"],
            "height": _rect_number(frame, "height", DEFAULT_WINDOW_HEIGHT)
            - margins["top"]
            - margins["bottom"],
        },
        None,
    )


def _comparison_rects(tree: dict, *, backend: str) -> dict[int, dict]:
    """Return the rects that geometry verification compares on this backend."""
    if backend != "i3":
        return _live_rects(tree)
    result: dict[int, dict] = {}
    for node in _live_window_nodes(tree):
        rect = _i3_client_rect(node)
        if rect is not None:
            result[node["id"]] = rect
    return result


def _live_window_types(tree: dict, *, backend: str) -> dict[int, str]:
    """Map live window ids to their container types.

    i3 calls a floating window a con inside a floating_con wrapper. The
    wrapper, or the node's own `floating` field, stands in for Sway's
    `floating_con` type here.
    """
    i3 = backend == "i3"
    result: dict[int, str] = {}

    def walk(node: dict, floating: bool) -> None:
        floating = floating or node.get("type") == "floating_con"
        if (
            node.get("type") in ("con", "floating_con")
            and is_window_node(node)
            and node.get("id") is not None
        ):
            node_type = str(node.get("type", ""))
            if i3 and (floating or str(node.get("floating", "")).endswith("_on")):
                node_type = "floating_con"
            result[node["id"]] = node_type
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            if isinstance(child, dict):
                walk(child, floating)

    walk(tree, False)
    return result


def _live_window_state(
    tree: dict, *, backend: str
) -> tuple[dict[int, dict], dict[int, str | None], dict[int, str]]:
    """Return the live rects, workspace placements, and container types.

    The geometry waits ask one tree read for all three, so they are derived
    together here instead of each caller repeating the three lines.
    """
    return (
        _comparison_rects(tree, backend=backend),
        _live_window_placements(tree),
        _live_window_types(tree, backend=backend),
    )


def _normalised_rect(rect: Mapping[str, Any]) -> dict:
    """Return a complete rect using the same defaults as geometry restore."""
    return {
        "x": _rect_number(rect, "x", 0),
        "y": _rect_number(rect, "y", 0),
        "width": _rect_number(rect, "width", DEFAULT_WINDOW_WIDTH),
        "height": _rect_number(rect, "height", DEFAULT_WINDOW_HEIGHT),
    }


def _rect_value(rect: Mapping[str, Any], key: str) -> int | None:
    """Return a rect member as an int, or None when it is not a number."""
    return _finite_int(rect.get(key))


def _rect_matches(live: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    """Report whether a live rect is the rect that was saved."""
    keys = ("x", "y", "width", "height")
    live_values = [_rect_value(live, key) for key in keys]
    if any(value is None for value in live_values):
        return False
    return live_values == [_rect_value(expected, key) for key in keys]


def _settled_tree(
    targets: list[GeometryTarget], deadline: float, *, backend: str
) -> tuple[dict | None, bool]:
    """Read the live tree until the target windows stop changing.

    An application asks for its own size right after it maps, and that request
    can land after the restore placed the window. Two consecutive target
    states that agree mean the request has been applied, so the rect can be
    compared with the saved one instead of with a value that is about to
    change. Unrelated layout churn does not hold up this wait.

    Args:
        targets: The saved windows and their live ids to observe.
        deadline: The monotonic time after which the tree is returned as it
            is.

    Returns:
        The last tree that was read and whether the target state settled.
        The tree is None when it cannot be read before the deadline.
    """
    previous: tuple[tuple[int, tuple[int | None, ...], str | None, str], ...] | None = (
        None
    )
    while True:
        try:
            tree = get_tree()
        except OSError:
            if time.monotonic() >= deadline:
                return None, False
            time.sleep(_GEOMETRY_POLL_INTERVAL)
            continue
        rects, placements, types = _live_window_state(tree, backend=backend)
        state = tuple(
            (
                win_id,
                tuple(
                    _rect_value(rects.get(win_id, {}), key)
                    for key in ("x", "y", "width", "height")
                ),
                placements.get(win_id),
                types.get(win_id, ""),
            )
            for _node, win_id, _workspace, _request, _expected in targets
        )
        if previous is not None and state == previous:
            return tree, True
        previous = state
        if time.monotonic() >= deadline:
            return tree, False
        time.sleep(_GEOMETRY_POLL_INTERVAL)


def _wait_for_floating_geometry(
    targets: list[GeometryTarget], deadline: float, *, backend: str
) -> tuple[dict[int, dict], dict[int, str | None], dict[int, str], bool]:
    """Wait until every target has its expected rect and workspace.

    Two consecutive matching reads are required so a transient tree value is
    not mistaken for the final state. The state read last is returned with a
    flag saying whether that final read succeeded, so the caller must treat
    the maps as unverified while the flag is unset.
    """
    last_rects: dict[int, dict] = {}
    last_placements: dict[int, str | None] = {}
    last_types: dict[int, str] = {}
    previous_matched = False
    while True:
        readable = True
        matched = False
        try:
            tree = get_tree()
        except OSError:
            readable = False
            tree = None
        if tree is not None:
            last_rects, last_placements, last_types = _live_window_state(
                tree, backend=backend
            )
            matched = True
            for _node, win_id, workspace, _request, expected in targets:
                live = last_rects.get(win_id)
                if (
                    live is None
                    or not _rect_matches(live, expected)
                    or last_placements.get(win_id) != workspace
                    or last_types.get(win_id) != "floating_con"
                ):
                    matched = False
                    break
            if matched and previous_matched:
                return last_rects, last_placements, last_types, True
            previous_matched = matched
        else:
            previous_matched = False

        if time.monotonic() >= deadline:
            if matched:
                # Give a first matching observation one confirmation read,
                # even when it arrived at the deadline.
                continue
            return last_rects, last_placements, last_types, readable
        time.sleep(_GEOMETRY_POLL_INTERVAL)


def _focus_staging(ctx: RestoreContext) -> bool:
    """Focus the restore staging workspace without masking an active error."""
    try:
        focused = cmd(_workspace_cmd(RESTORE_STAGING_WORKSPACE))
    except Exception as exc:
        log.exception("Failed to focus the restore staging workspace")
        ctx.add_failure(f"could not focus staging workspace: {exc}")
        return False
    if not focused:
        ctx.add_failure("could not focus staging workspace")
    return focused


def _verify_floating_geometry(
    workspaces: list[WorkspaceNode], ctx: RestoreContext
) -> None:
    """Check the saved floating geometry against the live tree.

    An application asks for its own size right after it maps, and that request
    can land after the restore placed the window. The live rect is therefore
    read back once the target windows have settled. The saved geometry is
    always applied once more after that wait, then the result is polled until
    the expected rect and workspace are observed twice in a row. This closes
    the window in which a late application request can override the restore.

    Sway applies ``move position`` in the focused workspace. The target
    workspace is therefore always focused before the geometry is reapplied.
    Focus then returns to staging, where late windows can still be recovered.
    The caller performs the final recovery and reconciliation before it
    leaves staging and restores the requested destination focus.

    On i3 the saved rect and the requested rect are frame rects. The live
    client rect is derived from the frame rect and `window_rect`. i3 does not
    always expose `window_rect`. The verification then reports that limit for
    the window instead of claiming that its geometry was checked.
    """
    backend = ctx.settings.backend
    i3 = backend == "i3"
    targets: list[GeometryTarget] = []
    # Hidden scratchpad windows are parked rather than placed on a
    # workspace, so they carry no live rect to compare against.
    for node, workspace, floating in _saved_window_targets(workspaces, []):
        if not floating or workspace is None:
            continue
        # Some apps own their geometry. Their saved windows carry no rect to
        # compare with the live tree.
        if handler_for(node_app_id(node)).placement.skip_geometry_verification:
            continue
        # A fullscreen window fills its output, so its live rect is not the
        # saved one.
        if node.get("fullscreen_mode", 0):
            continue
        win_id = _placed_window_id(node, ctx)
        if win_id is None:
            continue
        saved = node.get("rect", {})
        targets.append((node, win_id, workspace, saved, saved))
    if not targets:
        return

    # Keep late mappings on staging while the application settles. The
    # final recovery pass can then find and place those windows.
    if not _focus_staging(ctx):
        return
    tree, stable = _settled_tree(
        targets, time.monotonic() + _GEOMETRY_SETTLE_TIMEOUT, backend=backend
    )
    if tree is None:
        ctx.add_failure(
            "floating geometry could not be verified: live tree unavailable"
        )
        return
    if not stable:
        ctx.add_failure("floating geometry did not settle")
        return
    live_rects = _comparison_rects(tree, backend=backend)
    placements = _live_window_placements(tree)
    live_types = _live_window_types(tree, backend=backend)
    live_nodes = {node["id"]: node for node in _live_window_nodes(tree)} if i3 else {}
    ctx.placements = placements

    to_apply: list[GeometryTarget] = []
    for node, win_id, workspace, request, _saved in targets:
        live = live_rects.get(win_id)
        if win_id not in placements:
            _record_missing(ctx, node)
            continue
        if live is None:
            if i3 and win_id in live_nodes:
                _margins, reason = _i3_frame_margins(live_nodes[win_id])
                ctx.add_failure(
                    f"{_failure_label(node)}: "
                    f"{reason or 'i3 did not expose the geometry data'}. "
                    "Client geometry could not be verified"
                )
            else:
                ctx.add_failure(f"{_failure_label(node)}: geometry is unavailable")
            continue
        if live_types.get(win_id) != "floating_con":
            ctx.add_failure(f"{_failure_label(node)}: window is not floating")
            continue
        clamped: Mapping[str, Any] = _clamp_rect_to_output(
            _normalised_rect(request), workspace, tree=tree
        )
        expected: Mapping[str, Any] = clamped
        if i3:
            converted, reason = _i3_expected_client_rect(clamped, live_nodes[win_id])
            if converted is None:
                ctx.add_failure(
                    f"{_failure_label(node)}: "
                    f"{reason or 'i3 did not expose the geometry data'}. "
                    "Client geometry could not be verified"
                )
                continue
            expected = converted
        to_apply.append((node, win_id, workspace, clamped, expected))

    if not to_apply:
        return

    by_workspace: dict[str, list[GeometryTarget]] = {}
    for target in to_apply:
        by_workspace.setdefault(target[2], []).append(target)

    applied: list[GeometryTarget] = []
    for workspace, group in by_workspace.items():
        # `move position` acts in the focused workspace. Focus the target
        # even when it is also the requested destination. If the switch
        # fails, applying the move could relocate the window to the wrong
        # workspace, so the group is not changed. A dropped connection is
        # one of those failures: the restore has to keep going so staging
        # is still swept and the destination still ends up focused.
        try:
            focused = cmd(_workspace_cmd(workspace))
        except OSError:
            log.exception("Failed to focus workspace %r", workspace)
            focused = False
        if not focused:
            for node, _win_id, _workspace, _request, _expected in group:
                ctx.add_failure(
                    f"{_failure_label(node)}: could not focus workspace "
                    f"{workspace!r} to restore its geometry"
                )
            continue
        try:
            for node, win_id, target_workspace, request, expected in group:
                try:
                    if placements.get(win_id) != target_workspace:
                        _ensure_on_workspace(win_id, target_workspace, ctx)
                    log.info(
                        "Reapplying the saved geometry of %s: %s -> %s",
                        _failure_label(node),
                        live_rects.get(win_id),
                        expected,
                    )
                    if i3:
                        _apply_i3_geometry(win_id, request)
                    else:
                        _apply_sway_geometry(
                            win_id, request, target_workspace, backend=backend
                        )
                except OSError as exc:
                    # Report the window and keep the loop going: the other
                    # groups and the final sweep still have to run.
                    log.exception(
                        "Failed to reapply the geometry of %s", _failure_label(node)
                    )
                    ctx.add_failure(f"{_failure_label(node)}: {exc}")
                    continue
                applied.append((node, win_id, target_workspace, request, expected))
        finally:
            _focus_staging(ctx)

    if not applied:
        return
    after_rects, after_placements, after_types, readable = _wait_for_floating_geometry(
        applied, time.monotonic() + _GEOMETRY_SETTLE_TIMEOUT, backend=backend
    )
    if not readable:
        ctx.add_failure(
            "floating geometry could not be verified: live tree unavailable"
        )
        return
    ctx.placements = after_placements
    for node, win_id, workspace, _request, expected in applied:
        live = after_rects.get(win_id)
        actual_workspace = after_placements.get(win_id)
        if win_id not in after_placements:
            _record_missing(ctx, node)
            continue
        if after_types.get(win_id) != "floating_con":
            ctx.add_failure(f"{_failure_label(node)}: window is not floating")
        if live is None:
            ctx.add_failure(
                f"{_failure_label(node)}: geometry is unavailable, expected {expected}"
            )
        elif not _rect_matches(live, expected):
            kind = "client rect" if i3 else "geometry"
            ctx.add_failure(
                f"{_failure_label(node)}: {kind} is {live}, expected {expected}"
            )
        if actual_workspace != workspace:
            ctx.add_failure(
                f"{_failure_label(node)}: workspace is {actual_workspace!r}, "
                f"expected {workspace!r}"
            )


def _apply_marks(win_id: int, marks: list[str]) -> None:
    """Apply saved marks to a window."""
    for mark in marks:
        if not _MARK_SAFE.match(mark):
            log.warning("skipping mark with unsupported characters: %r", mark)
            continue
        cmd(f"[con_id={win_id}] mark {mark}")


def _apply_fullscreen(win_id: int, fullscreen_mode: int) -> None:
    """Apply saved fullscreen state to a window.

    Use the explicit enable/disable forms: the bare command toggles, so a
    rerun over an already-fullscreen window would leave it in the wrong state.
    """
    if fullscreen_mode == 2:
        cmd(f"[con_id={win_id}] fullscreen enable global")
    elif fullscreen_mode == 1:
        cmd(f"[con_id={win_id}] fullscreen enable")
    else:
        cmd(f"[con_id={win_id}] fullscreen disable")


def _apply_border(win_id: int, border: str) -> None:
    """Apply a saved floating border style (Sway and i3 names match)."""
    if border in ("normal", "pixel", "none"):
        cmd(f"[con_id={win_id}] border {border}")


def _apply_percent(win_id: int, percent: float | None, parent_layout: str) -> None:
    """Restore a window's share of its parent split."""
    # `Snapshot` already dropped a non-finite or boolean share, so the only
    # value left to refuse is a missing one.
    if percent is None:
        return
    # Skip shares near 0 or 1, including single-window splits. There is
    # nothing to resize, and sway returns a parse error for those values.
    if float(percent) >= 0.99 or float(percent) <= 0.01:
        return
    ppt = round(float(percent) * 100)
    if ppt <= 0 or ppt >= 100:
        return
    if parent_layout == "splitv":
        cmd(f"[con_id={win_id}] resize set height {ppt} ppt")
    elif parent_layout == "splith":
        cmd(f"[con_id={win_id}] resize set width {ppt} ppt")
    elif parent_layout in ("tabbed", "stacking"):
        return
    else:
        cmd(f"[con_id={win_id}] resize set width {ppt} ppt")


def _layout_cmd(layout: str, *, backend: str) -> str:
    """Return the layout name to send, or an empty string to skip it.

    Sway's tree reports "stacked" but its command is "stacking". Both
    compositors reject names they do not know, so the name is checked
    against the ones the running compositor accepts.
    """
    name = "stacking" if layout == "stacked" else layout
    allowed = _LAYOUTS.get(backend, _LAYOUTS["sway"])
    if name not in allowed:
        log.warning("skipping unsupported layout %r", layout)
        return ""
    return name


def _apply_layout(layout: str, *, backend: str) -> None:
    """Apply a container layout when the compositor supports it."""
    name = _layout_cmd(layout, backend=backend)
    if name:
        cmd(f"layout {name}")


def _resolve_window(node: WindowNode, ctx: RestoreContext) -> int | None:
    """Return the live window id for a saved node.

    The normal path reads the id that materialization already resolved. A
    node that bypassed materialization, such as a hidden scratchpad window
    launched just before it is parked, falls back to launching on demand. A
    grouped app asks its group restore for the id instead.
    """
    if ctx.registry.has(node):
        return ctx.registry.resolve(node)
    if handler_for(canonical_app_id(node_app_id(node))).grouped:
        return get_helium_restored_id(node, ctx)
    return launch_and_get_id(node, ctx.claimed_ids)


def _record_missing(ctx: RestoreContext, node: WindowNode) -> None:
    """Record a saved window that did not come back."""
    if handler_for(canonical_app_id(node_app_id(node))).on_demand:
        # A window spawned by its own keybinding is not lost.
        return
    ctx.add_missing(_failure_label(node))


def _restore_floating(node: WindowNode, ctx: RestoreContext) -> None:
    """Restore one floating window."""
    if node["type"] != "window":
        return
    app_id = node_app_id(node)
    win_id = _resolve_window(node, ctx)
    if not win_id:
        _record_missing(ctx, node)
        return

    _apply_marks(win_id, node.get("marks", []))
    _ensure_on_workspace(win_id, ctx.current_workspace, ctx)

    rect = node.get("rect", {})
    fullscreen_mode = node.get("fullscreen_mode", 0)
    scratchpad_state = node.get("scratchpad_state", "none")
    placement = handler_for(canonical_app_id(app_id)).placement

    if placement.geometry_only:
        _apply_geometry(
            win_id, rect, ctx.current_workspace, backend=ctx.settings.backend
        )
        _apply_fullscreen(win_id, fullscreen_mode)
        return

    if scratchpad_state != "none" and not placement.ignore_saved_scratchpad:
        cmd(f"[con_id={win_id}] floating enable")
        _apply_border(win_id, node.get("border") or "normal")
        cmd(f"[con_id={win_id}] move scratchpad")
        cmd(f"[con_id={win_id}] scratchpad show")
        _apply_geometry(
            win_id, rect, ctx.current_workspace, backend=ctx.settings.backend
        )
        _apply_fullscreen(win_id, fullscreen_mode)
        return

    cmd(f"[con_id={win_id}] floating enable")
    # A plain floating window keeps exactly the border it was saved with.
    # An empty one is left to the compositor default.
    _apply_border(win_id, node.get("border", ""))

    _apply_geometry(win_id, rect, ctx.current_workspace, backend=ctx.settings.backend)
    _apply_fullscreen(win_id, fullscreen_mode)


def _hidden_group_label(group: ContainerNode) -> str:
    """Return a readable name for a hidden scratchpad group."""
    windows = list(_iter_windows(group))
    if not windows:
        return "hidden scratchpad group"
    first = _failure_label(windows[0])
    if len(windows) == 1:
        return f"hidden scratchpad group ({first})"
    return f"hidden scratchpad group ({first} and {len(windows) - 1} more)"


def _last_tiled_depth(node: SnapshotNode) -> int | None:
    """Return how many parent steps reach a node's last tiled container.

    A window returns zero. A container returns one plus the depth of its last
    tiled child. A container with no tiled children returns None.

    Args:
        node: The saved node to inspect.

    Returns:
        The parent step count, or None when no tiled window exists.
    """
    if node.get("type") == "window":
        return 0
    container = cast(ContainerNode | WorkspaceNode, node)
    children = container.get("nodes", [])
    if not children:
        return None
    depth = _last_tiled_depth(children[-1])
    return None if depth is None else depth + 1


def _materialize_hidden_group(group: ContainerNode, ctx: RestoreContext) -> bool:
    """Launch the windows of a hidden group and record their live ids.

    Args:
        group: The saved group container.
        ctx: The restore context that holds the registry.

    Returns:
        True when every window has a live id.
    """
    for window in _iter_windows(group):
        if ctx.registry.has(window):
            if ctx.registry.resolve(window) is not None:
                continue
            _record_missing(ctx, window)
            return False
        try:
            win_id = _resolve_window(window, ctx)
        except Exception as exc:
            log.exception("Failed to launch hidden %s", _failure_label(window))
            _record_failure(ctx, window, exc)
            return False
        if not win_id:
            _record_missing(ctx, window)
            return False
        ctx.registry.adopt(window, win_id)
    return True


def _apply_hidden_group_borders(group: ContainerNode, ctx: RestoreContext) -> None:
    """Restore the saved border style of every window in a hidden group."""
    for window in _iter_windows(group):
        win_id = _placed_window_id(window, ctx)
        if win_id is None:
            continue
        _apply_border(win_id, window.get("border") or "normal")


def _verify_hidden_group_parked(group: ContainerNode, ctx: RestoreContext) -> None:
    """Check that every window of a hidden group reached the scratchpad.

    The live tree is the condition. The check ends when the windows are all
    in the scratchpad, when a window leaves the tree, or when the deadline
    passes.

    Args:
        group: The saved group container.
        ctx: The restore context that collects failures.
    """
    label = _hidden_group_label(group)
    windows = [
        (window, win_id)
        for window in _iter_windows(group)
        if (win_id := _placed_window_id(window, ctx)) is not None
    ]
    deadline = time.monotonic() + _SCRATCHPAD_PARK_TIMEOUT
    reason = ""
    while True:
        try:
            placements = _live_window_placements(get_tree())
        except OSError as exc:
            reason = f"live tree unavailable: {exc}"
            placements = None
        if placements is not None:
            missing = [
                _failure_label(window)
                for window, win_id in windows
                if win_id not in placements
            ]
            if missing:
                ctx.add_failure(
                    f"{label}: {', '.join(missing)} vanished before the group "
                    "was parked"
                )
                return
            if all(
                placements.get(win_id) == SCRATCHPAD_WORKSPACE
                for _window, win_id in windows
            ):
                return
            reason = "the windows are still visible"
        if time.monotonic() >= deadline:
            ctx.add_failure(f"{label}: {reason or 'the park could not be verified'}")
            return
        time.sleep(_SCRATCHPAD_POLL_INTERVAL)


def _restore_hidden_group(group: ContainerNode, ctx: RestoreContext) -> bool:
    """Build a hidden scratchpad group and park it as one container.

    The existing arrangement walk rebuilds the group on the restore
    workspace. The focused group container is then moved to the scratchpad,
    so its internal layout and order survive.

    Args:
        group: The saved group container.
        ctx: The restore context for this run.

    Returns:
        True when the group path handled the node. False when the caller
        should restore the group as separate windows instead.
    """
    windows = list(_iter_windows(group))
    if not windows:
        return True
    if any(
        handler_for(canonical_app_id(node_app_id(window))).placement.park_only
        for window in windows
    ):
        log.info(
            "The hidden scratchpad group holds a keybind window. "
            "Restoring its windows separately."
        )
        return False
    depth = _last_tiled_depth(group)
    if depth is None:
        log.info(
            "The hidden scratchpad group has no tiled windows. "
            "Restoring its windows separately."
        )
        return False
    if not _materialize_hidden_group(group, ctx):
        return False

    # A group is built on its own workspace so the walk starts from a known
    # root. i3 accepts this name, unlike the internal scratch restore name.
    staging = RESTORE_STAGING_WORKSPACE
    previous = ctx.current_workspace
    ctx.current_workspace = staging
    label = _hidden_group_label(group)
    try:
        if not cmd(_workspace_cmd(staging)):
            ctx.add_failure(f"{label}: could not focus {staging!r}")
            return True
        _focus_workspace_root(staging, _read_tree(ctx))
        _restore_node(group, ctx)
        _apply_hidden_group_borders(group, ctx)
        # The walk leaves the focus on the root of the last child. One
        # parent step reaches the group container.
        if not cmd("focus parent"):
            ctx.add_failure(f"{label}: could not focus the group container")
            return True
        if not cmd("move scratchpad"):
            ctx.add_failure(f"{label}: move scratchpad failed")
            return True
        _verify_hidden_group_parked(group, ctx)
        if previous:
            # Focus the workspace that was in use before the group was built.
            # An empty staging workspace disappears only when its own output
            # loses focus, so leaving it focused would keep it alive.
            cmd(_workspace_cmd(previous))
        return True
    finally:
        ctx.current_workspace = previous


def _restore_hidden_group_flat(group: ContainerNode, ctx: RestoreContext) -> None:
    """Restore a group's children as separate hidden windows."""
    for child in group.get("nodes", []) + group.get("floating_nodes", []):
        _restore_hidden_scratchpad(cast(ScratchpadNode, child), ctx)


def _restore_hidden_scratchpad(node: ScratchpadNode, ctx: RestoreContext) -> None:
    """Restore a hidden scratchpad window or group.

    A group keeps its container shape and internal layout. The group is
    rebuilt with the arrangement walk and moved to the scratchpad as one
    container. A flat window falls back to the per-window path.

    Args:
        node: The saved scratchpad node.
        ctx: The restore context for this run.
    """
    if node.get("type") != "window":
        group = cast(ContainerNode, node)
        if not _restore_hidden_group(group, ctx):
            _restore_hidden_group_flat(group, ctx)
        return
    window = cast(WindowNode, node)
    app_id = node_app_id(window)
    win_id = _resolve_window(window, ctx)
    if not win_id:
        _record_missing(ctx, window)
        return

    _apply_marks(win_id, window.get("marks", []))

    if handler_for(canonical_app_id(app_id)).placement.park_only:
        # Keep the border so the keybind can find the window again, then park
        # it out of sight. The compositor owns its other placement state.
        _apply_border(win_id, window.get("border") or "normal")
        _park_in_scratchpad(win_id, window, ctx)
        return

    # Geometry is applied on the current staging workspace, whose origin
    # matches a normal workspace on the same output. i3 refuses to switch to
    # SCRATCH_RESTORE_WORKSPACE because it is an internal name, so on i3 the
    # caller stays on the restored workspace and passes it through ctx below.
    staging = (
        SCRATCH_RESTORE_WORKSPACE
        if ctx.settings.backend != "i3"
        else ctx.current_workspace
    )
    _ensure_on_workspace(win_id, staging, ctx)
    cmd(f"[con_id={win_id}] floating enable")
    # Every scratchpad path falls back to the chromed style an older state
    # file was restored with when it carries no border of its own.
    _apply_border(win_id, window.get("border") or "normal")
    _apply_geometry(
        win_id, window.get("rect", {}), staging, backend=ctx.settings.backend
    )
    _park_in_scratchpad(win_id, window, ctx)


def _failure_label(node: SnapshotNode) -> str:
    """Return a readable name for a window that failed to restore."""
    return str(node.get("name") or node_app_id(node) or node.get("type", "window"))


def _record_failure(ctx: RestoreContext, node: SnapshotNode, exc: Exception) -> None:
    """Record a failed window so the rest of the session still restores."""
    ctx.add_failure(f"{_failure_label(node)}: {exc}")


def _restore_child(
    node: SnapshotNode, ctx: RestoreContext, parent_layout: str | None
) -> None:
    """Restore one tiled child, keeping a failure local to that child."""
    try:
        _restore_node(node, ctx, parent_layout=parent_layout)
    except Exception as exc:
        log.exception("Failed to restore %s", _failure_label(node))
        _record_failure(ctx, node, exc)


def _restore_floating_child(node: WindowNode, ctx: RestoreContext) -> None:
    """Restore one floating child, keeping a failure local to that child."""
    try:
        _restore_floating(node, ctx)
    except Exception as exc:
        log.exception("Failed to restore %s", _failure_label(node))
        _record_failure(ctx, node, exc)


def _focus_saved_root(node: SnapshotNode) -> None:
    """Focus the restored root of a saved node.

    After a node is restored, focus sits on its last tiled window. Walking
    up by the saved depth of that window reaches the node's own container.
    The next sibling must be created beside this container, not inside it.

    Args:
        node: The saved node that was just restored.
    """
    depth = _last_tiled_depth(node)
    if depth is None:
        return
    for _ in range(depth):
        cmd("focus parent")


def _reapply_workspace_layout(name: str, layout: str, ctx: RestoreContext) -> None:
    """Put the saved layout back on a workspace root after a child changed it.

    The layout command acts on the focused container. A command that is sent
    while the workspace root has children can wrap them in a new container
    on i3. The command is therefore sent only when the live root layout
    differs from the saved one.

    Args:
        name: The workspace name.
        layout: The saved workspace root layout.
        ctx: The restore context that caches the live tree.
    """
    tree = _read_tree(ctx)
    if tree is None:
        return
    workspace = _find_live_workspace(tree, name)
    if workspace is None:
        return
    if _shape_layout(workspace.get("layout")) == _shape_layout(layout):
        return
    _focus_workspace_root(name, tree)
    _apply_layout(layout, backend=ctx.settings.backend)


def _restore_node(
    node: SnapshotNode, ctx: RestoreContext, parent_layout: str | None = None
) -> None:
    """Restore a saved workspace, container, or window node."""
    ntype = node.get("type")

    if ntype == "workspace":
        workspace = cast(WorkspaceNode, node)
        name = workspace["name"]
        ctx.current_workspace = name
        if not cmd(_workspace_cmd(name)):
            ctx.add_failure(f"workspace {name!r}: could not focus or create it")
            return
        if _restore_workspace_output(workspace, ctx):
            # The move can change the focus, so return to the workspace
            # before the walk places its children.
            cmd(_workspace_cmd(name))
        _focus_workspace_root(name, _read_tree(ctx))
        _apply_layout(workspace["layout"], backend=ctx.settings.backend)
        children = list(workspace.get("nodes", []))
        seed_index: int | None = None
        if (
            len(children) > 1
            and children[0].get("type") == "con"
            and children[0].get("nodes")
            and children[-1].get("type") == "window"
        ):
            # Sway keeps the workspace root layout when a split has only one
            # root child. Restore the last sibling first, then build the
            # leading container beside it. Thus the split creates a real
            # container instead of changing the root layout.
            seed_index = len(children) - 1
            seed = children[seed_index]
            cmd(_workspace_cmd(name))
            _focus_workspace_root(name, _read_tree(ctx))
            _restore_child(seed, ctx, parent_layout=workspace["layout"])
        direction = "up" if workspace["layout"] == "splitv" else "left"
        for index, child in enumerate(children):
            if index == seed_index:
                continue
            cmd(_workspace_cmd(name))
            _focus_workspace_root(name, _read_tree(ctx))
            _restore_child(child, ctx, parent_layout=workspace["layout"])
            if seed_index is not None:
                # The new child was appended after the seed. Move it before
                # the seed so the saved order is kept.
                _focus_saved_root(child)
                cmd(f"move {direction}")
            # A restored child can change the focused container and the
            # root layout. Put the saved layout back before the next
            # sibling is placed.
            _reapply_workspace_layout(name, workspace["layout"], ctx)
        for child in workspace.get("floating_nodes", []):
            cmd(_workspace_cmd(name))
            _focus_workspace_root(name, _read_tree(ctx))
            _restore_floating_child(cast(WindowNode, child), ctx)

    elif ntype == "con":
        container = cast(ContainerNode, node)
        children = container.get("nodes", [])
        if children:
            _restore_child(children[0], ctx, parent_layout=container["layout"])
            # The first child can be a container. Focus its root before the
            # split, so the split wraps the whole child instead of its last
            # window.
            _focus_saved_root(children[0])
            orientation = "v" if container["layout"] == "splitv" else "h"
            cmd(f"split {orientation}")
            _apply_layout(container["layout"], backend=ctx.settings.backend)
            for child in children[1:]:
                _restore_child(child, ctx, parent_layout=container["layout"])
                # The next child must become a sibling of this one. A
                # container child would otherwise keep the focus inside.
                _focus_saved_root(child)
        for child in container.get("floating_nodes", []):
            _restore_floating_child(cast(WindowNode, child), ctx)

    elif ntype == "window":
        window = cast(WindowNode, node)
        win_id = _resolve_window(window, ctx)
        if not win_id:
            _record_missing(ctx, window)
            return
        _apply_marks(win_id, window.get("marks", []))
        _ensure_on_workspace(win_id, ctx.current_workspace, ctx)
        cmd(f"[con_id={win_id}] focus")
        _apply_fullscreen(win_id, window.get("fullscreen_mode", 0))
        _apply_percent(win_id, window.get("percent"), parent_layout or "")


def restore_session(
    *,
    notify_user: bool = True,
    workspace_filter: str | None = None,
    settings: Settings | None = None,
) -> None:
    """Restore the previously saved Sway/i3 session.

    Acquire the interprocess operation lock to serialize against
    concurrent save/restore invocations (for example, from power-control
    bindings), then hand off to _restore_session_locked().

    Args:
        notify_user: Whether to show desktop notifications.
        workspace_filter: Restores only this workspace when set,
            otherwise restores everything.
        settings: The backend and paths for this run. The current
            environment is read when it is omitted.
    """
    settings = settings or Settings.from_environment()
    with settings_context(settings):
        if not settings.paths.state_file.exists():
            log.info("No session file found.")
            return

        # Fill in the compositor's display variables before any app is launched.
        # A restore triggered from a login script or a systemd unit can run
        # without them, and the apps would then fail to reach the display server.
        apply_compositor_env(settings)

        # Check that the compositor is reachable before touching anything.
        # Without this, every window would fail one by one and the user would
        # see a traceback per window instead of one clear message.
        try:
            get_tree(settings)
        except OSError as exc:
            log.warning("Cannot reach the window manager: %s", exc)
            if notify_user:
                notify("session restore failed: cannot reach the window manager")
            raise

        with operation_lock(settings.paths):
            _restore_session_locked(
                notify_user=notify_user,
                workspace_filter=workspace_filter,
                settings=settings,
            )


def _count_windows(node: SnapshotNode | dict) -> int:
    """Count the windows under a live or saved node."""
    if node.get("type") == "window":
        return 1
    if node.get("type") in ("con", "floating_con") and node_app_id(node):
        return 1
    node_dict = cast(dict, node)
    total = 0
    for child in node_dict.get("nodes", []):
        total += _count_windows(child)
    for child in node_dict.get("floating_nodes", []):
        total += _count_windows(child)
    return total


def diff_sessions(*, settings: Settings | None = None) -> bool:
    """Show a plain-English diff of the live and saved sessions.

    Args:
        settings: The backend and paths for this run. The current
            environment is read when it is omitted.

    Returns:
        True when the diff was printed, False when the saved session or the
        live tree could not be read.
    """
    settings = settings or Settings.from_environment()
    state_file = settings.paths.state_file
    try:
        with open(state_file, encoding="utf-8") as f:
            payload = json.load(f)
        saved_ws, saved_hidden, saved_bg, _ = _normalise_restore_payload(payload)
    except (
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        StateValidationError,
    ) as exc:
        print(f"Saved session unreadable: {exc}")
        return False

    try:
        live_tree = get_tree(settings)
    except OSError as exc:
        print(f"Cannot read live tree: {exc}")
        return False
    finally:
        with suppress(OSError):
            close_connection()

    live_ws: dict[str, int] = {}
    for ws in walk_tree(live_tree):
        if ws.get("type") != "workspace" or ws.get("name") == SCRATCHPAD_WORKSPACE:
            continue
        name = ws.get("name")
        if not isinstance(name, str):
            continue
        count = 0
        for n in ws.get("nodes", []):
            count += _count_windows(n)
        for n in ws.get("floating_nodes", []):
            count += _count_windows(n)
        live_ws[name] = count

    saved_ws_map: dict[str, WorkspaceNode] = {
        ws["name"]: ws for ws in saved_ws if isinstance(ws.get("name"), str)
    }
    print("Live vs Saved diff:")
    all_names = sorted(set(live_ws) | set(saved_ws_map))
    for name in all_names:
        live_c = live_ws.get(name)
        saved = saved_ws_map.get(name)
        if saved:
            # Both sides count with the same predicate: `_count_windows`.
            saved_c = sum(_count_windows(n) for n in saved.get("nodes", [])) + sum(
                _count_windows(n) for n in saved.get("floating_nodes", [])
            )
        else:
            saved_c = None
        if live_c is None:
            print(f"  ws {name}: would create {saved_c} windows (currently missing)")
        elif saved_c is None:
            print(f"  ws {name}: {live_c} live windows would remain (not in saved)")
        elif live_c == saved_c:
            print(f"  ws {name}: {live_c} windows matches saved")
        else:
            print(f"  ws {name}: live {live_c} vs saved {saved_c} would recreate")

    if saved_hidden:
        print(f"  hidden scratchpad: {len(saved_hidden)} windows saved")
    if saved_bg:
        print(f"  background apps: {len(saved_bg)} saved")

    if not saved_ws and not saved_hidden:
        print("  Saved session is empty")
    return True


def _restore_session_locked(
    *,
    notify_user: bool = True,
    workspace_filter: str | None = None,
    settings: Settings | None = None,
) -> None:
    """Run the restore under the operation lock."""
    settings = settings or Settings.from_environment()
    with settings_context(settings):
        _restore_session_locked_body(
            notify_user=notify_user,
            workspace_filter=workspace_filter,
            settings=settings,
        )


def _restore_session_locked_body(
    *,
    notify_user: bool = True,
    workspace_filter: str | None = None,
    settings: Settings | None = None,
) -> None:
    """Perform the session restoration under the operation lock."""
    settings = settings or Settings.from_environment()
    state_file = settings.paths.state_file
    if not state_file.exists():
        log.info("No session file found.")
        return

    def _notify(msg: str, **kw) -> None:
        """Notify the user when notifications are enabled."""
        if notify_user:
            notify(msg, **kw)

    try:
        with open(state_file, encoding="utf-8") as f:
            payload = json.load(f)
        workspaces, hidden_scratchpad, background_apps, focused_workspace = (
            _normalise_restore_payload(payload)
        )
        if workspace_filter:
            orig = len(workspaces)
            workspaces = [ws for ws in workspaces if ws.get("name") == workspace_filter]
            if not workspaces:
                _notify(
                    f"workspace {workspace_filter} not in saved session",
                    urgency="normal",
                )
                log.warning(
                    "Workspace filter %s not found in %s", workspace_filter, state_file
                )
                return
            hidden_scratchpad = []
            # A filtered restore covers one workspace only. The background
            # apps belong to the whole session, so they are left alone:
            # an empty list keeps background apps from launching.
            background_apps = []
            # The saved focus may name a workspace outside the filter, so
            # the restore finishes on the workspace it actually restored.
            focused_workspace = workspace_filter
            log.info(
                "Restoring only workspace %s (%d/%d)",
                workspace_filter,
                len(workspaces),
                orig,
            )
            _notify(
                f"restoring only workspace {workspace_filter}...",
                urgency="critical",
                timeout_ms=0,
            )
    except (
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        StateValidationError,
    ) as exc:
        _notify("session restore skipped: invalid session file", urgency="normal")
        log.warning("Invalid session file %s: %s", state_file, exc)
        return

    ctx = RestoreContext(settings=settings)
    # A filtered restore covers one workspace, so the browser must not
    # replay its whole session: that would reopen the windows saved on
    # every other workspace.
    ctx.helium_restore_last_session = workspace_filter is None
    destination = focused_workspace or "1"
    destination_ready = False

    try:
        _notify(
            "<b>don't move!</b> restoring previous session...",
            timeout_ms=0,
            urgency="critical",
        )

        for ws in workspaces:
            collect_helium_nodes(ws, ctx)

        for node in hidden_scratchpad:
            collect_helium_nodes(node, ctx)

        def _arrange(group: list[WorkspaceNode]) -> None:
            """Place a group of workspaces, keeping failures local."""
            for ws in group:
                try:
                    _restore_node(ws, ctx)
                except Exception as exc:
                    ctx.add_failure(f"{ws.get('name', '?')}: {exc}")
                    log.exception(
                        "Partial restore failure in workspace %s", ws.get("name")
                    )

        # Launch every visible window before placing any of them. A window
        # that maps mid-walk can steal focus and split the wrong container.
        # They map on a staging workspace so placement can move each one into
        # its saved container. A window already on its target workspace would
        # be left where it is and the nesting would not be rebuilt.
        visible_windows = [win for ws in workspaces for win in _iter_windows(ws)]
        hidden_windows = [
            win for node in hidden_scratchpad for win in _iter_windows(node)
        ]
        # A restore that was interrupted leaves some of its windows live. A
        # rerun reuses those instead of launching a second copy of the app,
        # so the session converges instead of doubling.
        _adopt_live_windows(visible_windows + hidden_windows, ctx)
        if visible_windows:
            cmd(_workspace_cmd(RESTORE_STAGING_WORKSPACE))
        _materialize(visible_windows, ctx)

        # Every window exists by now, so the workspaces are arranged in the
        # order they were saved. No workspace has to wait for the browser.
        _arrange(workspaces)

        if hidden_scratchpad and settings.backend != "i3":
            # Stage geometry on a scratch workspace before parking the windows
            # in the scratchpad. i3 rejects switching to internal workspaces,
            # so it stays on the restored workspace instead.
            cmd(_workspace_cmd(SCRATCH_RESTORE_WORKSPACE))
        if hidden_scratchpad:
            # Hidden windows are launched just before they are parked, so they
            # are not left visible on a normal workspace while the rest of the
            # session is arranged.
            for node in hidden_scratchpad:
                try:
                    _restore_hidden_scratchpad(node, ctx)
                except Exception as exc:
                    ctx.add_failure(f"hidden scratchpad {_failure_label(node)}: {exc}")
                    log.exception("Failed to restore hidden scratchpad window")

        # Reconcile after every workspace is arranged. Windows can drift
        # after the walk places them, and an interrupted restore leaves some
        # of them elsewhere. This pass moves them back by con id and verifies
        # the result before the session is reported as restored.
        #
        # The reconciliation runs before the recovery. A window whose
        # container died is bound to the replacement first. Thus the sweep
        # does not report it as a window that matches no saved window.
        _reconcile_placements(workspaces, hidden_scratchpad, ctx)
        _recover_late_windows(workspaces, hidden_scratchpad, ctx)

        # An application asks for its own size right after it maps, and that
        # request can land after the walk placed the window. The floating
        # geometry is therefore checked against the live tree and applied
        # again when the window no longer matches it. This runs while staging
        # is focused so a window that maps during the settle pass can still
        # be recovered.
        _verify_floating_geometry(workspaces, ctx)

        # Leave the staging workspaces only after they are empty. The final
        # sweep and reconciliation happen before the destination is focused,
        # so windows that mapped during the geometry pass are recovered and
        # windows that disappeared are reported as missing.
        destination_ready = _finish_staging(
            workspaces,
            hidden_scratchpad,
            ctx,
            destination,
        )

    except Exception:
        _notify("session restore failed")
        log.exception("Session restore failed.")
        raise
    finally:
        # The summary is collected before this block, so a focus problem
        # here can no longer reach this run's report: it is logged instead.
        if not destination_ready:
            try:
                if not cmd(_workspace_cmd(destination)):
                    log.warning(
                        "Could not restore destination workspace %s", destination
                    )
            except Exception:
                log.exception("Could not restore destination workspace %s", destination)
        ctx.registry.close()
        close_connection()

    message = "<b>session restored successfully.</b>"
    if ctx.failures or ctx.missing:
        # Both kinds of loss are reported: a partial failure says a window
        # came back in the wrong state, a missing one says it never came
        # back at all. Hiding either hides the reason the session is short.
        summary = []
        if ctx.failures:
            summary.append(f"Partial failures: {len(ctx.failures)}")
        if ctx.missing:
            summary.append(f"{len(ctx.missing)} window(s) did not come back")
        _notify(f"{message} {'; '.join(summary)}. See logs.", urgency="normal")
    else:
        _notify(f"{message} you can safely move now.")
    if ctx.failures:
        log.warning("Partial restore failures: %s", ", ".join(ctx.failures))
    if ctx.missing:
        log.warning("Windows not restored: %s", ", ".join(ctx.missing))
    log.info("Restore complete.")

    # Daemon checks and background launches are best effort. Running them
    # after the session is usable keeps a slow probe from holding up the
    # success notification.
    try:
        restore_background_apps(
            background_apps or [],
            cache=ProcCache.snapshot() if background_apps else None,
            notify_user=notify_user,
            settings=settings,
        )
    except Exception:
        log.exception("Background app restore failed")
