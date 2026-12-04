"""Paths, constants, application profiles, and runtime settings."""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict


def _xdg_dir(env_var: str, fallback: Path) -> Path:
    """Return an XDG directory from the environment, or a fallback."""
    value = os.environ.get(env_var)
    if value:
        return Path(value)
    return fallback


def detect_backend() -> str:
    """Return the window manager backend in use: ``"i3"`` or ``"sway"``.

    Sway and i3 share the i3 IPC protocol, but they expose different window
    identities and use separate state files. An explicit
    ``SESSION_MANAGER_BACKEND`` wins so tests and nested sessions can pin the
    choice. Otherwise the compositor's socket and desktop environment decide.
    """
    override = os.environ.get("SESSION_MANAGER_BACKEND", "").strip().lower()
    if override in ("i3", "sway"):
        return override

    has_sway = bool(os.environ.get("SWAYSOCK"))
    has_i3 = bool(os.environ.get("I3SOCK"))
    if has_sway != has_i3:
        return "sway" if has_sway else "i3"

    desktops = " ".join(
        os.environ.get(name, "")
        for name in ("XDG_CURRENT_DESKTOP", "DESKTOP_SESSION", "XDG_SESSION_DESKTOP")
    ).lower()
    if "sway" in desktops:
        return "sway"
    if "i3" in desktops:
        return "i3"

    if os.environ.get("WAYLAND_DISPLAY"):
        return "sway"
    if os.environ.get("DISPLAY"):
        return "i3"
    return "sway"


@dataclass(frozen=True)
class SessionPaths:
    """Resolved filesystem paths for one session-manager command."""

    state_dir: Path
    state_file: Path
    nvim_session_dir: Path
    helium_config_dir: Path
    calibre_db: Path
    calibre_config: Path
    lock_file_name: str

    @classmethod
    def from_environment(
        cls,
        backend: str,
        *,
        state_dir: Path | None = None,
        config_dir: Path | None = None,
    ) -> SessionPaths:
        """Build the paths for a backend from the current environment.

        Args:
            backend: The compositor backend, ``"i3"`` or ``"sway"``.
            state_dir: Override the state directory. A test can pass a
                temporary directory here.
            config_dir: Override the XDG config directory.

        Returns:
            The paths that one command uses.
        """
        state_dir = state_dir or _xdg_dir(
            "XDG_STATE_HOME", Path.home() / ".local" / "state"
        )
        config_dir = config_dir or _xdg_dir("XDG_CONFIG_HOME", Path.home() / ".config")
        return cls(
            state_dir=state_dir,
            state_file=state_dir / f"{backend}_session.json",
            nvim_session_dir=state_dir / "nvim" / "sessions",
            helium_config_dir=config_dir / "net.imput.helium",
            calibre_db=Path.home() / "Library" / "metadata.db",
            calibre_config=config_dir / "calibre" / "viewer-webengine.json",
            lock_file_name=f"{backend}_session.lock",
        )

    @property
    def nvim_manager_dir(self) -> Path:
        """Return the directory that holds manager-owned nvim snapshots."""
        return self.state_dir / "nvim" / "manager"

    @property
    def nvim_swap_dir(self) -> Path:
        """Return the directory that holds nvim swapfiles."""
        return self.state_dir / "nvim" / "swap"


@dataclass(frozen=True)
class Settings:
    """The backend and paths resolved for one command run."""

    backend: str
    paths: SessionPaths

    @classmethod
    def from_environment(
        cls,
        *,
        backend: str | None = None,
        state_dir: Path | None = None,
        config_dir: Path | None = None,
    ) -> Settings:
        """Build settings from the environment at the time of the call.

        Args:
            backend: An explicit backend that wins over environment detection.
            state_dir: Override the state directory. A test can pass a
                temporary directory here.
            config_dir: Override the XDG config directory.

        Returns:
            The settings that one command uses.
        """
        backend = backend or detect_backend()
        return cls(
            backend=backend,
            paths=SessionPaths.from_environment(
                backend, state_dir=state_dir, config_dir=config_dir
            ),
        )


# Both window managers keep the i3 scratchpad workspace name.
SCRATCHPAD_WORKSPACE = "__i3_scratch"
SCRATCH_RESTORE_WORKSPACE = "__scratch_restore"
# Visible windows are materialized here before they are placed. i3 refuses
# names that start with "__", so this one must stay a normal workspace name.
RESTORE_STAGING_WORKSPACE = "_session_restore"
# Restore-only workspaces are an implementation detail. They are never saved
# as user workspaces and are dropped from an older state file.
STAGING_WORKSPACES = frozenset({RESTORE_STAGING_WORKSPACE, SCRATCH_RESTORE_WORKSPACE})

DEFAULT_WINDOW_WIDTH = 800
DEFAULT_WINDOW_HEIGHT = 600


def escape_cwd(cwd: str) -> str:
    """Escape a cwd for use as a snapshot or swap filename.

    Percent signs are escaped before separators so a directory whose name
    contains ``%`` cannot map to the same filename as a different directory
    whose separator became ``%``.
    """
    return re.sub(r"[/\\:]+", "%", cwd.replace("%", "%25"))


def _float_env(name: str, default: float) -> float:
    """Read a float environment variable, falling back on invalid input.

    Only a finite, non-negative number is accepted. A timeout of ``nan``
    or ``inf`` would break every deadline that uses it, and a negative
    one would make the deadline fire immediately.
    """
    try:
        value = float(os.environ.get(name, str(default)))
    except ValueError:
        return default
    if not math.isfinite(value) or value < 0:
        return default
    return value


IPC_REQUEST_TIMEOUT = _float_env("SWAY_SESSION_IPC_REQUEST_TIMEOUT", 1.0)

MANAGER_SESSIONOPTIONS = (
    "buffers,curdir,folds,globals,help,tabpages,winsize,winpos,localoptions,skiprtp"
)


class AppProfile(TypedDict):
    """Launch and matching behaviour for one supported application."""

    settle: float
    reject_floating: bool
    timeout: float
    singleton: bool


APP_PROFILES: dict[str, AppProfile] = {
    "vesktop": {
        "settle": 1.2,
        "reject_floating": True,
        "timeout": 30.0,
        "singleton": True,
    },
    "helium": {
        "settle": 0.3,
        "reject_floating": False,
        "timeout": 30.0,
        "singleton": False,
    },
    "thunar": {
        "settle": 0.3,
        "reject_floating": False,
        "timeout": 15.0,
        "singleton": False,
    },
    "org.pwmt.zathura": {
        # A large PDF can take tens of seconds to map its window on a cold
        # cache. The wait ends as soon as the window appears or the process
        # exits, so this is only the upper bound.
        "settle": 0.3,
        "reject_floating": False,
        "timeout": 60.0,
        "singleton": False,
    },
    "calibre-gui": {
        "settle": 1.0,
        "reject_floating": False,
        "timeout": 30.0,
        "singleton": True,
    },
    "calibre-ebook-viewer": {
        "settle": 0.3,
        "reject_floating": False,
        "timeout": 20.0,
        "singleton": False,
    },
}

DEFAULT_APP_PROFILE: AppProfile = {
    "settle": 0.3,
    "reject_floating": False,
    "timeout": 20.0,
    "singleton": False,
}

# How many saved windows restore launches at once. This bounds process
# fan-out; app-identity launches are serialized per app regardless.
MATERIALIZE_WORKERS = 4

# Shared timeouts for the waits other modules perform.
TERMINAL_WAIT_TIMEOUT = 15.0
APP_WAIT_TIMEOUT = 15.0
ZATHURA_DBUS_TIMEOUT = 2.0
ZATHURA_GOTO_PAGE_DEADLINE = 5.0
NVIM_RPC_TIMEOUT = 10.0
IPC_SUBSCRIBE_TIMEOUT = 5.0
WATCHER_JOIN_TIMEOUT = 1.0
WINDOW_SETTLE_POLL_INTERVAL = 0.1
# Reading a window's pid on i3 costs one X11 query, so scans of the whole
# tree while waiting for a new window are rate-limited.
WINDOW_TREE_SCAN_INTERVAL = 1.0
HELIUM_TITLE_GRACE_PERIOD = 2.5
HELIUM_ASSIGNMENT_TIMEOUT = 5.0
HELIUM_WINDOW_STALL_TIMEOUT = 3.0
# Save waits for a new Helium session file write. The wait is bounded so a
# browser that does not flush cannot hold up the whole session save.
HELIUM_FLUSH_TIMEOUT = 1.5
HELIUM_FLUSH_POLL_INTERVAL = 0.05

APP_ID_COMMANDS: dict[str, str] = {
    "vesktop": "vesktop",
    "blueman-manager": "blueman-manager",
    "pavucontrol": "pavucontrol",
    # Qt5 wrapper desktop entry, which pins qt5ct.
    "org.keepassxc.KeePassXC": "gtk-launch org.keepassxc.KeePassXC",
    "calibre-gui": "calibre",
}

# X11 exposes only WM_CLASS (class/instance), while Wayland apps have an
# app_id. i3 reports class names such as "Thunar" or "Helium", so map the
# common ones onto the lower-case identifiers used by Sway and the handlers.
APP_ID_ALIASES: dict[str, str] = {
    "thunar": "thunar",
    "zathura": "org.pwmt.zathura",
    "org.pwmt.zathura": "org.pwmt.zathura",
    "helium": "helium",
    "helium-browser": "helium",
    "calibre": "calibre-gui",
    "calibre-gui": "calibre-gui",
    "calibre-ebook-viewer": "calibre-ebook-viewer",
    "kitty": "kitty",
    "mpv": "mpv",
    "vesktop": "vesktop",
    "blueman-manager": "blueman-manager",
    "pavucontrol": "pavucontrol",
    "org.keepassxc.keepassxc": "org.keepassxc.KeePassXC",
    "keepassxc": "org.keepassxc.KeePassXC",
}


def canonical_app_id(value: str) -> str:
    """Normalize an app_id or WM_CLASS to the identifier used in state files."""
    value = (value or "").strip()
    if not value:
        return ""
    return APP_ID_ALIASES.get(value.lower(), value.lower())


# The drop terminal runs under this X11 WM_CLASS instance, which is what the
# window manager's `for_window` rule keys on. Both the launcher and the save-side
# classifier share it so a restored drop terminal stays recognisable.
DROP_TERMINAL_INSTANCE = "scratchpad_term"

# The mark the drop terminal window carries. It shares its value with the
# title, but it is a separate fact: the compositor's `for_window` rule and
# the save-side classifier read them from different places.
DROP_TERMINAL_MARK = "drop_term"

# Titles the transient helper terminals use. They come and go on their own, so
# saving them would resurrect scratch helpers on the next restore.
TRANSIENT_TERMINAL_TITLES = frozenset(("topgrade_term", "clipboard_term"))
DROP_TERMINAL_TITLE = "drop_term"
