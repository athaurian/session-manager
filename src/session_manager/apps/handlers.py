"""One boundary for per-application capture, launch, and identity.

Save, restore, and the launchers each need app-specific knowledge: which
fields a window saves, how the app is started, and how a live window is
recognised as the saved one. This table is the single place that holds it,
so none of those callers grows its own app-id chain.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableSet
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..proc_cache import ProcCache
from ._common import Placement

# Returns the app-specific fields to merge into a saved window.
Capture = Callable[
    [Mapping[str, Any], int, ProcCache, Settings | None], dict[str, object]
]
CaptureWithoutSettings = Callable[
    [Mapping[str, Any], int, ProcCache], dict[str, object]
]


def _capture_without_settings(capture: CaptureWithoutSettings) -> Capture:
    """Adapt a capture that needs no settings to the handler signature."""

    def run(
        source: Mapping[str, Any],
        pid: int,
        cache: ProcCache,
        _settings: Settings | None,
    ) -> dict[str, object]:
        return capture(source, pid, cache)

    return run


# Launches the app and returns the window it opened.
Launch = Callable[[Mapping[str, Any], MutableSet[int]], int | None]
# Refines a live window's app id, or returns None to drop the window.
Classify = Callable[[dict, str], str | None]
# Decides whether a live window carries a saved window's app identity.
SameIdentity = Callable[[Mapping[str, Any], Mapping[str, Any]], bool]


@dataclass(frozen=True)
class AppHandler:
    """Everything save and restore need to know about one application.

    Attributes:
        launch: Starts the app and returns its window, or None when the app
            is restored as a group instead of one window at a time.
        dedicated: The app has its own launcher, so the generic
            command-or-desktop-entry path must not start it.
        capture: Adds the app's own fields to a saved window.
        classify: Turns a live window's app id into the saved one, or None
            when the window should not be saved.
        pid_matched: The launch waits for the window owned by the process it
            started, so two launches of the same app cannot claim each
            other's window.
        grouped: One launch brings back every saved window of this app.
        on_demand: The window is spawned by its own keybinding, so a missing
            one is not reported as lost.
        same_identity: Decides an identity match that plain app ids cannot
            decide, as with a dropdown terminal in a plain terminal app.
        placement: Rules that restore follows when it places this app's
            floating and hidden windows.
    """

    launch: Launch | None = None
    dedicated: bool = False
    capture: Capture | None = None
    classify: Classify | None = None
    pid_matched: bool = False
    grouped: bool = False
    on_demand: bool = False
    same_identity: SameIdentity | None = None
    placement: Placement = field(default_factory=Placement)

    @property
    def adoptable(self) -> bool:
        """Whether a live window may stand in for a saved one.

        A grouped app matches its own windows by title, so it is left alone.
        """
        return not self.grouped


def _handlers() -> tuple[dict[str, AppHandler], AppHandler]:
    """Build the handlers by canonical app id, and the fallback handler.

    The app modules are imported inside this function so the table is built
    once, at the end of this module's body. `generic.py` imports
    `handler_for` lazily, so neither import order starts a cycle.
    """
    from .calibre import capture_calibre, launch_ebook_viewer
    from .generic import launch_generic
    from .helium import HELIUM_PLACEMENT
    from .kitty import (
        KITTY_DROP_PLACEMENT,
        capture_kitty,
        classify_kitty,
        is_kitty_drop_identity,
        launch_kitty,
        launch_kitty_drop,
    )
    from .mpv import capture_mpv, launch_mpv
    from .thunar import capture_thunar, launch_thunar
    from .zathura import capture_zathura, launch_zathura

    return (
        {
            "kitty": AppHandler(
                launch=launch_kitty,
                dedicated=True,
                capture=capture_kitty,
                classify=classify_kitty,
                pid_matched=True,
            ),
            "kitty_drop": AppHandler(
                launch=launch_kitty_drop,
                dedicated=True,
                capture=capture_kitty,
                pid_matched=True,
                on_demand=True,
                same_identity=is_kitty_drop_identity,
                placement=KITTY_DROP_PLACEMENT,
            ),
            "org.pwmt.zathura": AppHandler(
                launch=launch_zathura,
                dedicated=True,
                capture=_capture_without_settings(capture_zathura),
                pid_matched=True,
            ),
            "calibre-ebook-viewer": AppHandler(
                launch=launch_ebook_viewer,
                dedicated=True,
                capture=capture_calibre,
            ),
            "thunar": AppHandler(
                launch=launch_thunar,
                dedicated=True,
                capture=_capture_without_settings(capture_thunar),
                # Thunar is single-instance over D-Bus, so its window is found
                # by app identity rather than by the launched pid.
            ),
            "mpv": AppHandler(
                launch=launch_mpv,
                dedicated=True,
                capture=_capture_without_settings(capture_mpv),
                pid_matched=True,
            ),
            "helium": AppHandler(
                grouped=True,
                dedicated=True,
                placement=HELIUM_PLACEMENT,
            ),
        },
        AppHandler(launch=launch_generic),
    )


_TABLE, _GENERIC = _handlers()


def handler_for(app_id: str) -> AppHandler:
    """Return the handler for a canonical app id.

    Any other app is started from its command or desktop entry, so it gets
    the generic handler.
    """
    return _TABLE.get(app_id, _GENERIC)
