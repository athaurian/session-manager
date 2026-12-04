"""Sway/i3 IPC connections, window watchers, and tree helpers."""

from __future__ import annotations

import json
import logging
import os
import select
import socket
import stat
import struct
import subprocess
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from queue import Empty, Queue
from typing import Any, Self

from .config import (
    IPC_REQUEST_TIMEOUT,
    IPC_SUBSCRIBE_TIMEOUT,
    WATCHER_JOIN_TIMEOUT,
    Settings,
    canonical_app_id,
    detect_backend,
)

log = logging.getLogger("session_manager")

# The settings for the command that is running. Save and restore bind it
# before worker threads start. A ContextVar keeps one command's backend from
# leaking into another command running in the same process.
_active_settings: ContextVar[Settings | None] = ContextVar(
    "session_manager_active_settings", default=None
)


def set_active_settings(settings: Settings | None) -> Settings | None:
    """Set the settings that IPC calls use by default. Return the old ones."""
    previous = _active_settings.get()
    _active_settings.set(settings)
    return previous


def active_settings() -> Settings | None:
    """Return the settings for the command that is running."""
    return _active_settings.get()


@contextmanager
def settings_context(settings: Settings) -> Iterator[None]:
    """Run a block with settings bound for every IPC call in the process."""
    previous = set_active_settings(settings)
    try:
        yield
    finally:
        set_active_settings(previous)


# Sway and i3 use the same IPC wire format. Magic stays "i3-ipc".
MAGIC = b"i3-ipc"
HEADER = struct.Struct("=6sII")

MSG_RUN_COMMAND = 0
MSG_SUBSCRIBE = 2
MSG_GET_TREE = 4

EVENT_BIT = 1 << 31
EVENT_WINDOW = 3

# How long a socket probe may wait before the path is taken for dead.
_SOCKET_PROBE_TIMEOUT = 0.25


class IpcError(OSError):
    """Error raised when the compositor's IPC socket cannot be reached or used.

    It is an ``OSError`` because every cause is an I/O failure on the
    socket: a missing socket file, a refused connection, a timeout, or a
    reply that cannot be parsed. Callers already guard IPC calls with
    ``except OSError`` to degrade gracefully, so the error has to be one.
    """


def _socket_from_binary(backend: str) -> str:
    """Ask i3 or Sway for its IPC socket path."""
    binary = "i3" if backend == "i3" else "sway"
    try:
        result = subprocess.run(
            [binary, "--get-socketpath"],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _socket_exists(path: str) -> bool:
    """Report whether a path is a live compositor socket.

    A socket file left behind by a compositor that has since died still
    looks like a socket, so the path is probed with a connection. A stale
    path would otherwise shadow the live one.
    """
    try:
        if not stat.S_ISSOCK(os.stat(path).st_mode):
            return False
    except OSError:
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(_SOCKET_PROBE_TIMEOUT)
    try:
        probe.connect(path)
    except OSError:
        return False
    finally:
        probe.close()
    return True


def resolve_socket_path(settings: Settings | None = None) -> str:
    """Find the live Sway/i3 IPC socket.

    SESSION_MANAGER_SOCK is an explicit override. Otherwise the backend's
    environment variable is preferred, then the other compositor's variable,
    then ``--get-socketpath`` from the matching binary. The settings backend
    restricts both the variables and the binary, so an i3 session never
    connects to Sway or vice versa. Candidates whose socket file no longer
    exists are skipped, so a value left over from a previous compositor run
    does not shadow the live socket.

    Args:
        settings: The backend and paths for this run. The current
            environment is read when it is omitted.

    Returns:
        The live socket path, or an empty string when none is found.
    """
    explicit = os.environ.get("SESSION_MANAGER_SOCK", "").strip()
    if explicit:
        return explicit

    settings = settings or active_settings()
    if settings is not None:
        backend = settings.backend
        pinned = backend in ("i3", "sway")
    else:
        backend = detect_backend()
        pinned = os.environ.get("SESSION_MANAGER_BACKEND", "").strip().lower() in (
            "i3",
            "sway",
        )
    other = "i3" if backend == "sway" else "sway"
    primary = "I3SOCK" if backend == "i3" else "SWAYSOCK"
    secondary = "SWAYSOCK" if backend == "i3" else "I3SOCK"
    names = (primary,) if pinned else (primary, secondary)
    binaries = (backend,) if pinned else (backend, other)

    candidates: list[str] = []
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            candidates.append(value)

    for candidate in binaries:
        value = _socket_from_binary(candidate)
        if value:
            candidates.append(value)

    for path in candidates:
        if _socket_exists(path):
            return path
    if candidates:
        log.warning("no live compositor socket found, tried: %s", ", ".join(candidates))
    return ""


@dataclass(frozen=True)
class WindowEvent:
    """One compositor window event with its container and timestamp."""

    change: str
    container: dict[str, Any]
    timestamp: float


def _pid_for_x11_window(window_id: int) -> int:
    """Return the PID owning an X11 window id, or 0 when unknown.

    i3 container trees omit `pid`; Chromium, kitty, and GTK apps still set
    `_NET_WM_PID`, which xdotool and xprop can read.
    """
    if not window_id:
        return 0
    commands = (
        ["xdotool", "getwindowpid", str(window_id)],
        ["xprop", "-id", str(window_id), "_NET_WM_PID"],
    )
    for cmd in commands:
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        for token in result.stdout.replace("=", " ").split():
            if token.isdigit():
                return int(token)
    return 0


def node_pid(node: dict) -> int:
    """Return a PID for a container, filling i3's missing `pid` from X11."""
    pid = node.get("pid")
    if isinstance(pid, int) and pid > 0:
        return pid
    window_id = node.get("window")
    if isinstance(window_id, int):
        return _pid_for_x11_window(window_id)
    return 0


class IpcConnection:
    """One Sway/i3 IPC socket for request/reply. Subscriptions need a
    dedicated instance.
    """

    def __init__(
        self,
        sock_path: str | None = None,
        request_timeout: float = IPC_REQUEST_TIMEOUT,
        *,
        settings: Settings | None = None,
    ) -> None:
        self.sock_path = sock_path or resolve_socket_path(settings)
        if not self.sock_path:
            raise IpcError(
                "no window manager IPC socket found "
                "(set SWAYSOCK, I3SOCK, or SESSION_MANAGER_SOCK)"
            )
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self.request_timeout = request_timeout

    # -- lifecycle -----------------------------------------------------

    def connect(self) -> IpcConnection:
        """Connect to the IPC socket and return this connection."""
        self.close()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(self.sock_path)
        except OSError as exc:
            s.close()
            raise IpcError(f"cannot connect to {self.sock_path}: {exc}") from exc
        self._sock = s
        return self

    def close(self) -> None:
        """Close the socket and drop the connection."""
        s = self._sock
        self._sock = None
        if s is None:
            return
        try:
            s.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            s.close()
        except OSError:
            pass

    # -- wire ----------------------------------------------------------

    def _send(self, msg_type: int, payload: str | bytes = b"") -> None:
        """Send one framed IPC message.

        The write has a deadline of its own: a compositor that stopped
        reading must not block the manager forever.
        """
        s = self._sock
        if s is None:
            raise IpcError("socket not connected")
        body = payload.encode("utf-8") if isinstance(payload, str) else payload
        data = HEADER.pack(MAGIC, len(body), msg_type) + body
        # A read may be told to wait forever, but a write never may: a
        # compositor that stopped reading must not block the manager.
        deadline = time.monotonic() + self.request_timeout
        while data:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise IpcError("IPC write timed out")
            try:
                _, writable, _ = select.select([], [s], [], timeout)
            except OSError as exc:
                raise IpcError("socket closed during select") from exc
            if not writable:
                raise IpcError("IPC write timed out")
            try:
                sent = s.send(data)
            except OSError as exc:
                raise IpcError("socket closed during send") from exc
            data = data[sent:]

    def _read_exact(self, n: int, deadline: float | None) -> bytes:
        """Read exactly n bytes, honouring an optional deadline."""
        s = self._sock
        if s is None:
            raise IpcError("socket not connected")

        chunks: list[bytes] = []
        remaining = n

        while remaining:
            if deadline is not None:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    raise TimeoutError("IPC read timeout")
                try:
                    readable, _, _ = select.select([s], [], [], wait)
                except OSError as exc:
                    raise IpcError("socket closed during select") from exc
                if not readable:
                    if chunks:
                        # Part of a message was read, so the stream is out
                        # of step and cannot be reused.
                        raise IpcError("IPC read timed out mid-message")
                    raise TimeoutError("IPC read timeout")

            try:
                chunk = s.recv(remaining)
            except OSError as exc:
                raise IpcError("socket closed during recv") from exc

            if not chunk:
                raise IpcError("socket closed by Sway")

            chunks.append(chunk)
            remaining -= len(chunk)

        return b"".join(chunks)

    def _recv(self, timeout: float | None = None) -> tuple[int, Any]:
        """Read one IPC message and return its type and decoded payload."""
        deadline = None if timeout is None else time.monotonic() + timeout
        magic, length, msg_type = HEADER.unpack(self._read_exact(HEADER.size, deadline))
        if magic != MAGIC:
            raise IpcError(f"bad IPC magic: {magic!r}")
        if not length:
            return msg_type, None
        # The header is already consumed, so a partial body cannot be
        # abandoned. The next read would parse the remainder as a header.
        body_deadline = (
            None if deadline is None else max(deadline, time.monotonic() + 0.1)
        )
        try:
            body = self._read_exact(length, body_deadline)
        except TimeoutError as exc:
            raise IpcError("IPC read timed out mid-message") from exc
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise IpcError("IPC reply was not valid UTF-8") from exc
        try:
            return msg_type, json.loads(text)
        except json.JSONDecodeError as exc:
            raise IpcError("IPC reply was not valid JSON") from exc

    # -- requests ------------------------------------------------------

    def command(self, cmd: str, *, timeout: float | None = None) -> list[dict]:
        """Run a compositor command. Return per-command results without
        raising on failure.
        """
        with self._lock:
            try:
                self._send(MSG_RUN_COMMAND, cmd)
                msg_type, payload = self._recv(
                    self.request_timeout if timeout is None else timeout
                )
            except TimeoutError as exc:
                # The reply may be half-read, so the stream is no longer
                # usable. Drop it and let the next call reconnect.
                self.close()
                raise IpcError(f"IPC request timed out: {exc}") from exc
            except OSError:
                # The reply may be half-read, so the stream is no longer
                # usable. Drop it and let the next call reconnect.
                self.close()
                raise
        if msg_type != MSG_RUN_COMMAND:
            raise IpcError(f"expected RUN_COMMAND reply, got {msg_type}")
        if not isinstance(payload, list):
            raise IpcError(f"RUN_COMMAND returned {type(payload).__name__}")
        return payload

    def get_tree(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Return the current compositor tree."""
        with self._lock:
            try:
                self._send(MSG_GET_TREE)
                msg_type, payload = self._recv(
                    self.request_timeout if timeout is None else timeout
                )
            except TimeoutError as exc:
                self.close()
                raise IpcError(f"IPC request timed out: {exc}") from exc
            except OSError:
                self.close()
                raise
        if msg_type != MSG_GET_TREE:
            raise IpcError(f"expected GET_TREE reply, got {msg_type}")
        if not isinstance(payload, dict):
            raise IpcError(f"GET_TREE returned {type(payload).__name__}")
        return payload


class WindowEventWatcher:
    """Window event stream on a dedicated IPC connection."""

    def __init__(
        self, sock_path: str | None = None, *, settings: Settings | None = None
    ) -> None:
        self._conn = IpcConnection(sock_path, settings=settings).connect()
        try:
            with self._conn._lock:
                self._conn._send(MSG_SUBSCRIBE, json.dumps(["window"]))
                msg_type, reply = self._conn._recv(timeout=IPC_SUBSCRIBE_TIMEOUT)
        except TimeoutError as exc:
            self._conn.close()
            raise IpcError("timed out subscribing to window events") from exc
        except Exception:
            self._conn.close()
            raise
        if msg_type != MSG_SUBSCRIBE:
            self._conn.close()
            raise IpcError(f"expected SUBSCRIBE reply, got {msg_type}")
        ok = reply.get("success") if isinstance(reply, dict) else False
        if not ok:
            self._conn.close()
            raise IpcError(f"SUBSCRIBE rejected: {reply!r}")

        self._queue: Queue[WindowEvent] = Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self) -> None:
        """Read window events until the watcher is closed."""
        while not self._stop.is_set():
            try:
                msg_type, payload = self._conn._recv(timeout=0.25)
            except TimeoutError:
                continue
            except (IpcError, OSError) as exc:
                if not self._stop.is_set():
                    log.warning("window event stream terminated: %s", exc)
                return

            if not (msg_type & EVENT_BIT):
                continue
            if (msg_type & ~EVENT_BIT) != EVENT_WINDOW:
                continue
            if not isinstance(payload, dict):
                continue

            container = payload.get("container")
            self._queue.put(
                WindowEvent(
                    change=payload.get("change", ""),
                    container=container if isinstance(container, dict) else {},
                    timestamp=time.monotonic(),
                )
            )

    def get(self, timeout: float) -> WindowEvent | None:
        """Wait for the next window event, or return None on timeout."""
        try:
            return self._queue.get(timeout=max(0.0, timeout))
        except Empty:
            return None

    def close(self) -> None:
        """Stop the reader thread and close the connection."""
        self._stop.set()
        self._conn.close()
        if self._thread.is_alive():
            self._thread.join(timeout=WATCHER_JOIN_TIMEOUT)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


# Shared connection + convenience wrappers

_shared: IpcConnection | None = None
_shared_key: tuple[str, str] | None = None
_shared_lock = threading.Lock()


def _connection_key(settings: Settings | None) -> tuple[str, str] | None:
    """Return the key that identifies the backend for a shared connection."""
    if settings is None:
        return None
    return (settings.backend, str(settings.paths.state_file))


def connection(settings: Settings | None = None) -> IpcConnection:
    """Return the lazily created process-wide command/query connection.

    Args:
        settings: The backend and paths for this run. The active settings,
            then the environment, are used when it is omitted.
    """
    global _shared, _shared_key
    settings = settings or active_settings()
    key = _connection_key(settings)
    with _shared_lock:
        if _shared is not None and _shared_key != key:
            # A connection belongs to one backend. Do not reuse it for a
            # different state or lock file.
            _shared.close()
            _shared = None
        if _shared is None or _shared._sock is None:
            # A closed connection means the previous one was dropped after
            # a failure, so a fresh socket is needed.
            _shared = IpcConnection(settings=settings).connect()
            _shared_key = key
        return _shared


def close_connection() -> None:
    """Close and forget the process-wide connection."""
    global _shared, _shared_key
    with _shared_lock:
        if _shared is not None:
            _shared.close()
            _shared = None
        _shared_key = None


def run_command(cmd: str, settings: Settings | None = None) -> list[dict]:
    """Run a compositor command without raising on failure."""
    return connection(settings).command(cmd)


def run_command_logged(cmd: str, settings: Settings | None = None) -> bool:
    """Run a compositor command and warn on failure.

    Return True when all subcommands succeed.
    """
    result = run_command(cmd, settings)
    bad = [r for r in result if not r.get("success", False)]
    if bad:
        log.warning("window manager command failed: %s -> %s", cmd, bad)
        return False
    return True


def get_tree(settings: Settings | None = None) -> dict[str, Any]:
    """Return the current compositor tree."""
    return connection(settings).get_tree()


# Tree helpers


def walk_tree(node: dict) -> Iterator[dict]:
    """Yield every node in a tree, depth-first."""
    yield node
    for child in node.get("nodes", []) + node.get("floating_nodes", []):
        yield from walk_tree(child)


def node_class(node: Mapping[str, Any]) -> str:
    """Return the X11 WM_CLASS name."""
    props = node.get("window_properties") or {}
    return props.get("class") or node.get("class") or ""


def node_instance(node: Mapping[str, Any]) -> str:
    """Return the X11 WM_CLASS instance, which i3 uses for drop terminals."""
    props = node.get("window_properties") or {}
    return props.get("instance") or node.get("instance") or ""


def node_app_id(node: Mapping[str, Any]) -> str:
    """Return a canonical app identity for a Wayland or X11 window.

    Sway exposes ``app_id`` for native Wayland clients and ``WM_CLASS`` for
    XWayland clients. i3 only has ``WM_CLASS``. Both are normalized to the
    lower-case identifiers stored in session files.
    """
    raw = node.get("app_id") or node_class(node) or node_instance(node) or ""
    return canonical_app_id(raw)


def matches_app(node: Mapping[str, Any], app_id: str, class_name: str) -> bool:
    """Report whether a live container matches a saved app identity."""
    requested = canonical_app_id(app_id)
    live = node_app_id(node)

    if requested:
        # A native Wayland app_id is authoritative: do not claim an
        # unrelated window just because its X11 class matches. On i3 the
        # canonical WM_CLASS already lives in `live`.
        return live == requested

    return bool(
        class_name
        and canonical_app_id(node_class(node)) == canonical_app_id(class_name)
    )


def is_window_node(node: Mapping[str, Any]) -> bool:
    """Report whether a node represents a window."""
    if node.get("type") not in ("con", "floating_con"):
        return False
    if node.get("id") is None:
        return False
    return bool(
        node.get("app_id")
        or node.get("pid")
        or node.get("window")
        or node.get("window_properties")
    )


def matching_window_ids_in_tree(
    tree: dict[str, Any], app_id: str, class_name: str
) -> list[int]:
    """Return the window ids in a tree that match an app identity."""
    return [
        n["id"]
        for n in walk_tree(tree)
        if n.get("type") in ("con", "floating_con")
        and matches_app(n, app_id, class_name)
        and n.get("id") is not None
    ]


def matching_window_ids(
    app_id: str, class_name: str, settings: Settings | None = None
) -> list[int]:
    """Return the ids of live windows that match an app identity."""
    return matching_window_ids_in_tree(get_tree(settings), app_id, class_name)
