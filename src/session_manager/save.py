"""Session save orchestration."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import time
from enum import IntEnum
from pathlib import Path
from typing import cast

from .apps.helium import wait_for_helium_session_flush
from .background import detect_background_apps
from .config import (
    HELIUM_FLUSH_TIMEOUT,
    SCRATCHPAD_WORKSPACE,
    STAGING_WORKSPACES,
    SessionPaths,
    Settings,
)
from .ipc import (
    IpcError,
    close_connection,
    get_tree,
    set_active_settings,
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
    WorkspaceNode,
)
from .proc_cache import ProcCache
from .sway_tree import clean_hidden_floating, clean_tree

log = logging.getLogger("session_manager")


class SaveStatus(IntEnum):
    """Result of a save attempt. Values match the CLI exit codes."""

    SAVED = 0
    FAILED = 1
    EMPTY_SKIPPED = 3


def _focused_workspace_name(tree: dict) -> str | None:
    """Return the name of the focused non-scratchpad workspace, if any."""

    def _walk(node: dict, ws_name: str | None) -> str | None:
        """Walk a subtree, tracking the enclosing workspace."""
        if node.get("type") == "workspace":
            ws_name = node.get("name")
        if node.get("focused"):
            if not ws_name:
                return None
            if ws_name == SCRATCHPAD_WORKSPACE or ws_name in STAGING_WORKSPACES:
                return None
            return ws_name
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            found = _walk(child, ws_name)
            if found:
                return found
        return None

    for output in tree.get("nodes", []):
        found = _walk(output, None)
        if found:
            return found
    return None


def _workspace_outputs(tree: dict) -> dict[str, str]:
    """Return the output name for each workspace in a live tree.

    Args:
        tree: The live compositor tree.

    Returns:
        A map from workspace name to output name.
    """
    outputs: dict[str, str] = {}

    def walk(node: dict, output: str | None) -> None:
        """Track the enclosing output while walking a subtree."""
        node_type = node.get("type")
        if node_type == "output":
            name = node.get("name")
            output = name if isinstance(name, str) and name else None
        elif node_type == "workspace" and output:
            name = node.get("name")
            if isinstance(name, str) and name:
                outputs[name] = output
        for child in node.get("nodes", []) + node.get("floating_nodes", []):
            walk(child, output)

    walk(tree, None)
    return outputs


def _contains_helium(node: SnapshotNode) -> bool:
    """Report whether a saved subtree holds a Helium window."""
    if node.get("type") == "window" and node.get("app_id") == "helium":
        return True
    if node.get("type") == "window":
        return False
    container = cast(WorkspaceNode | ContainerNode, node)
    return any(
        _contains_helium(child)
        for child in container.get("nodes", []) + container.get("floating_nodes", [])
    )


def _write_temp(path: Path, content: str) -> Path:
    """Write content beside `path` and return the temporary file."""
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(path.parent),
        prefix=f".{path.name}.tmp",
        delete=False,
    ) as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
        return Path(f.name)


def _fsync_dir(path: Path) -> None:
    """Flush a directory entry so a replace survives a crash."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_atomic(source: Path, destination: Path) -> None:
    """Copy a file through a temporary path, then replace the destination."""
    with tempfile.NamedTemporaryFile(
        dir=str(destination.parent),
        prefix=f".{destination.name}.tmp",
        delete=False,
    ) as f:
        tmp_path = Path(f.name)
    try:
        shutil.copy2(source, tmp_path)
        os.replace(tmp_path, destination)
        _fsync_dir(destination.parent)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


def _rotate_backups(paths: SessionPaths) -> str:
    """Rotate numbered backups without removing the live state file.

    The live file is copied to `.1` rather than renamed there, so a failed
    write still leaves the previous session at `paths.state_file`.
    """
    state_file = paths.state_file
    if not state_file.exists():
        return ""
    try:
        for i in range(3, 1, -1):
            src = state_file.with_name(f"{state_file.name}.{i - 1}")
            dst = state_file.with_name(f"{state_file.name}.{i}")
            if src.exists():
                # `replace` overwrites the destination atomically, so the old
                # backup is never missing for longer than the rename itself.
                src.replace(dst)
        first = state_file.with_name(f"{state_file.name}.1")
        # Copy through a temporary file so the new backup appears atomically
        # and a failed copy cannot leave a truncated destination.
        _copy_atomic(state_file, first)
        log.info("Rotated backups: %s -> %s.1/.2/.3", state_file, state_file)
        return " (backup .1 created)"
    except OSError as exc:
        log.warning("Backup rotation failed for %s: %s", state_file, exc)
        return ""


def _would_discard_a_populated_session(
    *,
    paths: SessionPaths,
    workspaces: list[WorkspaceNode],
    hidden_scratchpad: list[ScratchpadNode],
    background_apps: list[BackgroundApp],
) -> bool:
    """Report whether this payload would replace a populated session.

    A payload with no workspaces, no hidden scratchpad windows, and no
    background apps holds nothing to restore. It must not replace a state
    file that still has content unless the user forces it. A missing or
    unreadable state file cannot be populated, so it never blocks a save.
    """
    if workspaces or hidden_scratchpad or background_apps:
        return False
    state_file = paths.state_file
    if not state_file.exists():
        return False
    try:
        existing = Snapshot.from_payload(
            json.loads(state_file.read_text(encoding="utf-8"))
        )
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        StateValidationError,
    ):
        return False
    return bool(
        existing.workspaces or existing.hidden_scratchpad or existing.background_apps
    )


def save_session(
    *,
    notify_user: bool = True,
    force: bool = False,
    settings: Settings | None = None,
) -> SaveStatus:
    """Save the current Sway/i3 session to disk.

    Serialize every workspace, the hidden scratchpad, background apps, and
    the focused workspace, then rotate the previous state file to a numbered
    backup before writing the new one. Report an unreachable compositor, a
    failed write, or a refused empty save without raising.

    Args:
        notify_user: Whether to show desktop notifications.
        force: Write an empty session over a populated state file.
        settings: The backend and paths for this run. The current
            environment is read when it is omitted.

    Returns:
        ``SAVED`` when a snapshot was written, ``FAILED`` when the
        compositor was unreachable or the file could not be written, and
        ``EMPTY_SKIPPED`` when an empty save was refused.
    """
    settings = settings or Settings.from_environment()
    paths = settings.paths
    state_file = paths.state_file
    previous_settings = set_active_settings(settings)
    backup_msg = ""
    try:
        with operation_lock(paths):
            paths.state_dir.mkdir(parents=True, exist_ok=True)
            paths.nvim_session_dir.mkdir(parents=True, exist_ok=True)
            paths.nvim_manager_dir.mkdir(parents=True, exist_ok=True)

            # The flush reference is taken inside the lock and immediately
            # before the tree read. A wait outside the lock can miss a file
            # that another save already flushed.
            save_started = time.time()
            tree = get_tree()
            cache = ProcCache.snapshot()
            workspace_outputs = _workspace_outputs(tree)

            workspaces: list[WorkspaceNode] = []
            hidden_scratchpad: list[ScratchpadNode] = []

            for ws in walk_tree(tree):
                if ws.get("type") != "workspace":
                    continue
                if ws.get("name") == SCRATCHPAD_WORKSPACE:
                    for child in ws.get("nodes", []):
                        cleaned = clean_tree(child, cache, settings)
                        if cleaned:
                            hidden_scratchpad.append(cast(ScratchpadNode, cleaned))
                    for child in ws.get("floating_nodes", []):
                        hidden_scratchpad.extend(
                            clean_hidden_floating(child, cache, settings)
                        )
                    continue
                if ws.get("name") in STAGING_WORKSPACES:
                    # A restore staging workspace is an implementation
                    # detail, never part of a user's saved session.
                    continue
                cleaned = clean_tree(ws, cache, settings)
                if (
                    cleaned
                    and cleaned.get("type") == "workspace"
                    and (cleaned.get("nodes") or cleaned.get("floating_nodes"))
                ):
                    name = ws.get("name")
                    if not isinstance(name, str):
                        continue
                    workspace = cast(WorkspaceNode, cleaned)
                    workspace["name"] = name
                    output = workspace_outputs.get(name)
                    if output:
                        workspace["output"] = output
                    workspaces.append(workspace)

            background_apps = detect_background_apps(cache, tree=tree)

            payload = Snapshot(
                workspaces=workspaces,
                hidden_scratchpad=hidden_scratchpad,
                background_apps=background_apps,
                focused_workspace=_focused_workspace_name(tree),
            ).to_payload()

            if not force and _would_discard_a_populated_session(
                paths=paths,
                workspaces=workspaces,
                hidden_scratchpad=hidden_scratchpad,
                background_apps=background_apps,
            ):
                log.warning(
                    "Refusing to overwrite the populated session with an empty "
                    "one. Use --force to save the empty session."
                )
                if notify_user:
                    notify("session save skipped: the current session is empty")
                return SaveStatus.EMPTY_SKIPPED

            saved_helium = any(
                _contains_helium(node) for node in workspaces + hidden_scratchpad
            )
            helium_flushed = True
            if saved_helium and cache.process_named_running("helium"):
                helium_flushed = wait_for_helium_session_flush(
                    paths.helium_config_dir, reference=save_started
                )
            if not helium_flushed:
                log.warning(
                    "Helium session files did not flush within %.1fs before "
                    "save. Saving the rest of the session.",
                    HELIUM_FLUSH_TIMEOUT,
                )

            # The state file is the only session-state output. Restore reads
            # background_apps from it, so a save cannot split one session
            # across two files. Write the new payload before touching the
            # live file, so a failed write cannot leave the user without a
            # restorable session.
            content = json.dumps(payload, indent=2)
            tmp_path = _write_temp(state_file, content)
            try:
                backup_msg = _rotate_backups(paths)
                os.replace(tmp_path, state_file)
                _fsync_dir(paths.state_dir)
            except OSError:
                tmp_path.unlink(missing_ok=True)
                raise

            log.info("Session saved to %s%s", state_file, backup_msg)
    except IpcError as exc:
        # The compositor is unreachable, so there is nothing to save.
        # Report it plainly instead of raising a traceback at the user.
        log.warning("Cannot reach the window manager: %s", exc)
        if notify_user:
            notify("session save failed: cannot reach the window manager")
        return SaveStatus.FAILED
    except OSError as exc:
        log.warning("Could not write session file %s: %s", state_file, exc)
        if notify_user:
            notify("session save failed: could not write the session file")
        return SaveStatus.FAILED
    finally:
        set_active_settings(previous_settings)
        close_connection()

    if notify_user:
        notify(f"session saved successfully{backup_msg}")
    return SaveStatus.SAVED
