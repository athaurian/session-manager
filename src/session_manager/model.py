"""Versioned session snapshot model and per-node validation.

The saved session is a contract between save and restore. This module owns
that contract: the current version, the shape of the payload, and the rules
for repairing a damaged node. A bad node is dropped or stripped instead of
rejecting the whole session, so one unsupported window cannot make every
other window unrestorable.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal, Required, TypeAlias, TypedDict, cast

from .config import SCRATCHPAD_WORKSPACE

CURRENT_VERSION = 3
SUPPORTED_VERSIONS = frozenset({1, 2, 3})

_NODE_TYPES = frozenset({"workspace", "con", "window"})

# Workspaces the compositor owns. The scratchpad's windows are saved
# separately, so a workspace with this name in a payload is a damaged or
# hand-edited file rather than a user's workspace.
RESERVED_WORKSPACE_NAMES = frozenset({SCRATCHPAD_WORKSPACE})


class StateValidationError(ValueError):
    """Raised when a payload cannot be read as a session at all."""


class Rect(TypedDict, total=False):
    """A saved geometry rectangle with finite numeric members."""

    x: float
    y: float
    width: float
    height: float


WindowNode = TypedDict(
    "WindowNode",
    {
        "type": Required[Literal["window"]],
        "app_id": str,
        "class": str,
        "name": str,
        "pid": int,
        "fullscreen_mode": int,
        "rect": Rect,
        "marks": list[str],
        "border": str,
        "scratchpad_state": str,
        "percent": float,
        "cwd": str,
        "nvim_type": str,
        "nvim_snapshot": str,
        "nvim_snacks_sidecar": str,
        "session_file": str,
        "was_ssh": str,
        "zellij_session": str,
        "document_path": str,
        "calibre_format": str,
        "media_path": str,
        "folder_path": str,
        "page_number": int,
    },
    total=False,
)


class ContainerNode(TypedDict, total=False):
    """A saved split or tabbed container."""

    type: Required[Literal["con"]]
    layout: Required[str]
    nodes: Required[list[SnapshotNode]]
    floating_nodes: Required[list[SnapshotNode]]
    percent: float


class WorkspaceNode(TypedDict, total=False):
    """A saved workspace and its saved children."""

    type: Required[Literal["workspace"]]
    name: Required[str]
    layout: Required[str]
    nodes: Required[list[SnapshotNode]]
    floating_nodes: Required[list[SnapshotNode]]
    percent: float
    output: str


class BackgroundApp(TypedDict):
    """A background app that has no visible window."""

    app_id: str


SnapshotNode: TypeAlias = WindowNode | ContainerNode | WorkspaceNode
ScratchpadNode: TypeAlias = WindowNode | ContainerNode


class SnapshotPayload(TypedDict):
    """The current on-disk session payload."""

    version: int
    workspaces: list[WorkspaceNode]
    hidden_scratchpad: list[ScratchpadNode]
    background_apps: list[BackgroundApp]
    focused_workspace: str | None


def _is_finite(value: Any) -> bool:
    """Report whether a value is a finite number.

    Booleans are not numbers here: `True` is an `int` in Python, and a
    malformed state file must not be able to smuggle one through.
    """
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _clean_rect(rect: Any, path: str, issues: list[str]) -> Rect | None:
    """Return a rect with only finite numeric members."""
    if not isinstance(rect, dict):
        issues.append(f"{path} must be an object; dropped")
        return None
    cleaned: dict[str, Any] = {}
    for key in ("x", "y", "width", "height"):
        if key not in rect:
            continue
        value = rect[key]
        if not _is_finite(value):
            issues.append(f"{path}.{key} must be a finite number; dropped")
            continue
        cleaned[key] = value
    return cast(Rect, cleaned)


def _clean_marks(marks: Any, path: str, issues: list[str]) -> list[str]:
    """Return only the string marks, dropping anything else."""
    if not isinstance(marks, list):
        issues.append(f"{path} must be a list; dropped")
        return []
    cleaned: list[str] = []
    for index, mark in enumerate(marks):
        if not isinstance(mark, str):
            issues.append(f"{path}[{index}] must be a string; dropped")
            continue
        cleaned.append(mark)
    return cleaned


_WINDOW_STRING_FIELDS = (
    "app_id",
    "class",
    "name",
    "border",
    "scratchpad_state",
    "cwd",
    "nvim_type",
    "nvim_snapshot",
    "nvim_snacks_sidecar",
    "session_file",
    "was_ssh",
    "zellij_session",
    "document_path",
    "calibre_format",
    "media_path",
    "folder_path",
)
_WINDOW_INT_FIELDS = ("pid", "fullscreen_mode", "page_number")


def _clean_string_field(
    cleaned: dict[str, Any], key: str, path: str, issues: list[str]
) -> None:
    """Drop a string field that holds another type."""
    if key in cleaned and not isinstance(cleaned[key], str):
        issues.append(f"{path}.{key} must be a string; dropped")
        cleaned.pop(key, None)


def _clean_int_field(
    cleaned: dict[str, Any], key: str, path: str, issues: list[str]
) -> None:
    """Drop an integer field that holds another type."""
    if key not in cleaned:
        return
    value = cleaned[key]
    if not isinstance(value, int) or isinstance(value, bool):
        issues.append(f"{path}.{key} must be an integer; dropped")
        cleaned.pop(key, None)


def _clean_window(cleaned: dict[str, Any], path: str, issues: list[str]) -> WindowNode:
    """Validate every scalar field that WindowNode declares."""
    # A window is a leaf. A hand-edited file can add child keys, and a
    # container walk would then treat it as a container.
    cleaned.pop("nodes", None)
    cleaned.pop("floating_nodes", None)
    cleaned.pop("layout", None)
    for key in _WINDOW_STRING_FIELDS:
        _clean_string_field(cleaned, key, path, issues)
    for key in _WINDOW_INT_FIELDS:
        _clean_int_field(cleaned, key, path, issues)
    if "rect" in cleaned:
        rect = _clean_rect(cleaned["rect"], f"{path}.rect", issues)
        if rect is None:
            cleaned.pop("rect", None)
        else:
            cleaned["rect"] = rect
    if "marks" in cleaned:
        cleaned["marks"] = _clean_marks(cleaned["marks"], f"{path}.marks", issues)
    if "scratchpad_state" in cleaned and not cleaned["scratchpad_state"]:
        issues.append(f"{path}.scratchpad_state is empty; using none")
        cleaned["scratchpad_state"] = "none"
    if "percent" in cleaned and not _is_finite(cleaned["percent"]):
        issues.append(f"{path}.percent must be a finite number; dropped")
        cleaned.pop("percent", None)
    return cast(WindowNode, cleaned)


def _clean_node(node: Any, path: str, issues: list[str]) -> SnapshotNode | None:
    """Return a repaired node, or None when it cannot be used at all."""
    if not isinstance(node, dict):
        issues.append(f"{path} must be an object; dropped")
        return None

    ntype = node.get("type")
    if ntype not in _NODE_TYPES:
        issues.append(f"{path}.type is invalid or missing; dropped")
        return None

    cleaned: dict[str, Any] = dict(node)

    if ntype == "window":
        return _clean_window(cleaned, path, issues)

    if ntype == "workspace":
        name = cleaned.get("name")
        if not isinstance(name, str) or not name:
            issues.append(f"{path}.name must be a non-empty string; dropped")
            return None
        if name in RESERVED_WORKSPACE_NAMES:
            issues.append(f"{path}.name {name!r} is reserved; dropped")
            return None
        if "output" in cleaned:
            output = cleaned["output"]
            if not isinstance(output, str) or not output:
                issues.append(f"{path}.output must be a non-empty string; dropped")
                cleaned.pop("output", None)

    if not isinstance(cleaned.get("layout"), str):
        issues.append(f"{path}.layout must be a string; using splith")
        cleaned["layout"] = "splith"

    if "percent" in cleaned and not _is_finite(cleaned["percent"]):
        issues.append(f"{path}.percent must be a finite number; dropped")
        cleaned.pop("percent", None)

    for key in ("nodes", "floating_nodes"):
        children = cleaned.get(key, [])
        if not isinstance(children, list):
            issues.append(f"{path}.{key} must be a list; dropped")
            cleaned[key] = []
            continue
        repaired: list[SnapshotNode] = []
        for index, child in enumerate(children):
            child_path = f"{path}.{key}[{index}]"
            result = _clean_node(child, child_path, issues)
            if result is not None:
                repaired.append(result)
        cleaned[key] = repaired

    return cast(ContainerNode | WorkspaceNode, cleaned)


@dataclass
class Snapshot:
    """A parsed session payload with its source version and repairs."""

    workspaces: list[WorkspaceNode] = field(default_factory=list)
    hidden_scratchpad: list[ScratchpadNode] = field(default_factory=list)
    background_apps: list[BackgroundApp] | None = None
    focused_workspace: str | None = None
    version: int = CURRENT_VERSION
    issues: list[str] = field(default_factory=list)

    @classmethod
    def from_payload(cls, payload: Any) -> Snapshot:
        """Parse a saved payload, repairing what can be repaired.

        Raises:
            StateValidationError: The payload is not a session at all, or
                it declares a version this build cannot read.
        """
        if isinstance(payload, list):
            version = 1
            raw_workspaces: Any = payload
            raw_hidden: Any = []
            raw_background: Any = None
            raw_focused: Any = None
        elif isinstance(payload, dict):
            # A payload without a version is a hand-edited or truncated file
            # rather than one this project ever wrote: `save_session` always
            # emits `to_payload`'s explicit version. Such a file is read as
            # the version it was most likely saved as instead of being
            # refused, and every node in it is still repaired below.
            raw_version = payload.get("version", 2)
            if not isinstance(raw_version, int) or isinstance(raw_version, bool):
                raise StateValidationError("version must be an integer")
            if raw_version not in SUPPORTED_VERSIONS:
                raise StateValidationError(f"unsupported session version {raw_version}")
            version = raw_version
            raw_workspaces = payload.get("workspaces", [])
            raw_hidden = payload.get("hidden_scratchpad", [])
            raw_background = payload.get("background_apps")
            raw_focused = payload.get("focused_workspace")
        else:
            raise StateValidationError(
                "session payload must be an object or legacy list"
            )

        if not isinstance(raw_workspaces, list):
            raise StateValidationError("workspaces must be a list")
        if not isinstance(raw_hidden, list):
            raise StateValidationError("hidden_scratchpad must be a list")

        issues: list[str] = []

        workspaces: list[WorkspaceNode] = []
        for index, node in enumerate(raw_workspaces):
            result = _clean_node(node, f"workspaces[{index}]", issues)
            if result is None:
                continue
            if result.get("type") != "workspace":
                issues.append(f"workspaces[{index}] must be a workspace; dropped")
                continue
            workspaces.append(cast(WorkspaceNode, result))

        hidden_scratchpad: list[ScratchpadNode] = []
        for index, node in enumerate(raw_hidden):
            result = _clean_node(node, f"hidden_scratchpad[{index}]", issues)
            if result is None:
                continue
            if result.get("type") not in ("window", "con"):
                issues.append(
                    f"hidden_scratchpad[{index}] must be a window or container; dropped"
                )
                continue
            hidden_scratchpad.append(cast(ScratchpadNode, result))

        background_apps: list[BackgroundApp] | None = None
        if raw_background is not None:
            if not isinstance(raw_background, list):
                issues.append("background_apps must be a list; dropped")
            else:
                background_apps = []
                for index, app in enumerate(raw_background):
                    if not isinstance(app, dict):
                        issues.append(
                            f"background_apps[{index}] must be an object; dropped"
                        )
                        continue
                    app_id = app.get("app_id")
                    if not isinstance(app_id, str) or not app_id.strip():
                        issues.append(
                            f"background_apps[{index}].app_id must be a "
                            "non-empty string; dropped"
                        )
                        continue
                    background_apps.append({"app_id": app_id})

        focused_workspace: str | None = None
        if raw_focused is not None:
            if not isinstance(raw_focused, str) or not raw_focused:
                issues.append("focused_workspace must be a non-empty string; dropped")
            elif raw_focused in RESERVED_WORKSPACE_NAMES:
                issues.append(f"focused_workspace {raw_focused!r} is reserved; dropped")
            else:
                focused_workspace = raw_focused

        return cls(
            workspaces=workspaces,
            hidden_scratchpad=hidden_scratchpad,
            background_apps=background_apps,
            focused_workspace=focused_workspace,
            version=version,
            issues=issues,
        )

    def to_payload(self) -> SnapshotPayload:
        """Serialize to the current on-disk version."""
        return {
            "version": CURRENT_VERSION,
            "workspaces": self.workspaces,
            "hidden_scratchpad": self.hidden_scratchpad,
            "background_apps": self.background_apps or [],
            "focused_workspace": self.focused_workspace,
        }
