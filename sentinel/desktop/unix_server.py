"""Authenticated Unix-domain socket server for the Sentinel desktop gateway.

The server authenticates the connecting OS user before reading a frame. The
gateway remains responsible for bearer-session authentication and permissions.
This transport provides local peer authentication, not confidentiality or
executable identity.
"""

from __future__ import annotations

import os
import socket
import stat
import threading
from pathlib import Path
from typing import Any

from sentinel.api.constants import HTTPMethod
from sentinel.api.request import APIRequest
from sentinel.desktop.ipc_protocol import (
    PROTOCOL_VERSION,
    IPCFrameError,
    receive_frame,
    send_frame,
)
from sentinel.desktop.unix_transport import (
    UnixPeerAuthenticationError,
    verify_peer_uid,
    verify_socket_path,
)


class UnixIPCServerError(RuntimeError):
    """Raised when the Unix IPC server cannot safely start or operate."""


class UnixIPCServer:
    """Serve one bounded request per authenticated Unix socket connection."""

    def __init__(
        self,
        socket_path: str | os.PathLike[str],
        gateway: Any,
        *,
        expected_uid: int | None = None,
        connection_timeout: float = 5.0,
        backlog: int = 8,
    ) -> None:
        if not callable(getattr(gateway, "handle", None)):
            raise TypeError("gateway must provide a callable handle method.")
        if (
            isinstance(connection_timeout, bool)
            or not isinstance(connection_timeout, (int, float))
            or not 0 < connection_timeout <= 60
        ):
            raise ValueError(
                "connection_timeout must be greater than 0 and at most 60."
            )
        if type(backlog) is not int or not 1 <= backlog <= 128:
            raise ValueError("backlog must be an integer between 1 and 128.")
        if expected_uid is None:
            getuid = getattr(os, "getuid", None)
            if not callable(getuid):
                raise UnixIPCServerError("POSIX user identity is unavailable.")
            expected_uid = getuid()
        if type(expected_uid) is not int or expected_uid < 0:
            raise ValueError("expected_uid must be a non-negative integer.")

        self.socket_path = Path(socket_path)
        self._gateway = gateway
        self._expected_uid = expected_uid
        self._connection_timeout = float(connection_timeout)
        self._backlog = backlog
        self._listener: socket.socket | None = None
        self._active_connections: set[socket.socket] = set()
        self._shutdown_requested = False
        self._socket_identity: tuple[int, int] | None = None
        self._lock = threading.RLock()

    @property
    def is_running(self) -> bool:
        """Whether the listening socket is currently open."""
        with self._lock:
            return self._listener is not None

    def start(self) -> None:
        """Create a private socket endpoint, refusing unsafe existing paths."""
        with self._lock:
            if self._listener is not None:
                raise UnixIPCServerError("Unix IPC server is already running.")
            if not hasattr(socket, "AF_UNIX"):
                raise UnixIPCServerError("Unix-domain sockets are unavailable.")

            parent = self.socket_path.parent
            try:
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                # Canonicalize once so legitimate platform aliases (for example
                # macOS /var -> /private/var) do not remain in the bind path.
                parent = parent.resolve(strict=True)
                self.socket_path = parent / self.socket_path.name
                parent_info = os.lstat(parent)
                current = Path(parent.anchor)
                for component in parent.parts[1:]:
                    current = current / component
                    component_info = os.lstat(current)
                    if not stat.S_ISDIR(component_info.st_mode):
                        raise UnixIPCServerError(
                            "IPC directory ancestry contains a non-directory."
                        )
                    if stat.S_IMODE(component_info.st_mode) & 0o022:
                        sticky = bool(component_info.st_mode & stat.S_ISVTX)
                        if not sticky:
                            raise UnixIPCServerError(
                                "IPC directory ancestry is writable by other users."
                            )
            except OSError as exc:
                raise UnixIPCServerError(
                    "Unable to prepare the IPC directory."
                ) from exc
            if (
                not stat.S_ISDIR(parent_info.st_mode)
                or parent_info.st_uid != self._expected_uid
                or stat.S_IMODE(parent_info.st_mode) & 0o077
            ):
                raise UnixIPCServerError(
                    "IPC directory must be private and owner-controlled."
                )
            if os.path.lexists(self.socket_path):
                raise UnixIPCServerError("IPC socket path already exists.")

            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(str(self.socket_path))
                bound_metadata = os.lstat(self.socket_path)
                if not stat.S_ISSOCK(bound_metadata.st_mode):
                    raise UnixIPCServerError("Bound IPC endpoint is not a socket.")
                self._socket_identity = (
                    bound_metadata.st_dev,
                    bound_metadata.st_ino,
                )
                os.chmod(self.socket_path, 0o600)
                metadata = verify_socket_path(
                    self.socket_path,
                    expected_uid=self._expected_uid,
                )
                listener.listen(self._backlog)
                listener.settimeout(self._connection_timeout)
            except UnixIPCServerError:
                # Internal validation can fail after bind (for example if the
                # endpoint is replaced before its first metadata check). Always
                # close the listener, but only unlink when inode ownership was
                # established and still matches.
                listener.close()
                self._unlink_if_owned()
                raise
            except (OSError, UnixPeerAuthenticationError) as exc:
                listener.close()
                self._unlink_if_owned()
                raise UnixIPCServerError(
                    "Unable to establish a secure IPC socket."
                ) from exc

            self._socket_identity = (metadata.st_dev, metadata.st_ino)
            self._shutdown_requested = False
            self._listener = listener

    def serve_once(self) -> bool:
        """Accept and process one client; return False when accept times out."""
        with self._lock:
            listener = self._listener
        if listener is None:
            raise UnixIPCServerError("Unix IPC server is not running.")
        try:
            connection, _address = listener.accept()
        except TimeoutError:
            return False
        except OSError as exc:
            if not self.is_running:
                return False
            raise UnixIPCServerError("IPC listener failed.") from exc

        with self._lock:
            self._active_connections.add(connection)
            shutdown_requested = self._shutdown_requested
        if shutdown_requested:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        try:
            with connection:
                connection.settimeout(self._connection_timeout)
                try:
                    verify_peer_uid(connection, expected_uid=self._expected_uid)
                    message = receive_frame(connection)
                    if message["type"] != "request":
                        raise IPCFrameError("Only request messages are accepted.")
                    payload = message["payload"]
                    if set(payload) != {"method", "path", "headers", "body"}:
                        raise IPCFrameError("IPC request payload fields are invalid.")
                    method_value = payload["method"]
                    if not isinstance(method_value, str):
                        raise IPCFrameError("IPC request method is invalid.")
                    try:
                        method = HTTPMethod(method_value)
                    except ValueError as exc:
                        raise IPCFrameError(
                            "IPC request method is unsupported."
                        ) from exc
                    path = payload["path"]
                    headers = payload["headers"]
                    if (
                        not isinstance(path, str)
                        or not isinstance(headers, dict)
                        or not all(
                            isinstance(key, str) and isinstance(value, str)
                            for key, value in headers.items()
                        )
                    ):
                        raise IPCFrameError("IPC request fields are invalid.")

                    response = self._gateway.handle(
                        APIRequest(path, method, headers=headers, body=payload["body"])
                    )
                    send_frame(
                        connection,
                        {
                            "version": PROTOCOL_VERSION,
                            "request_id": message["request_id"],
                            "type": "response",
                            "payload": response.to_dict(),
                        },
                    )
                except (IPCFrameError, TypeError, ValueError, OSError):
                    # Do not disclose parser, filesystem, or authentication details.
                    return True
                except UnixPeerAuthenticationError:
                    return True
            return True
        finally:
            with self._lock:
                self._active_connections.discard(connection)

    def serve_forever(self, stop_event: threading.Event) -> None:
        """Process clients until stop_event is set or the listener is closed."""
        if not isinstance(stop_event, threading.Event):
            raise TypeError("stop_event must be a threading.Event.")
        try:
            while not stop_event.is_set():
                try:
                    self.serve_once()
                except UnixIPCServerError:
                    if stop_event.is_set() or not self.is_running:
                        break
                    raise
        finally:
            if stop_event.is_set() or not self.is_running:
                self.close()

    def shutdown(self, stop_event: threading.Event) -> None:
        """Signal the serving loop and wake a thread blocked in accept().

        The wake-up connection is local to this endpoint and carries no frame;
        serve_once closes it without dispatch when the loop observes the event.
        """
        if not isinstance(stop_event, threading.Event):
            raise TypeError("stop_event must be a threading.Event.")
        stop_event.set()
        with self._lock:
            self._shutdown_requested = True
            running = self._listener is not None
            socket_path = self.socket_path
            active_connections = tuple(self._active_connections)
        for connection in active_connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if not running:
            return
        try:
            wake = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                wake.settimeout(min(self._connection_timeout, 1.0))
                wake.connect(str(socket_path))
            finally:
                wake.close()
        except OSError:
            # The listener may have closed concurrently; the stop signal remains
            # authoritative and serve_forever will exit on its next iteration.
            pass

    def close(self) -> None:
        """Close the listener and unlink only the exact socket inode we created."""
        with self._lock:
            self._shutdown_requested = True
            listener = self._listener
            self._listener = None
            active_connections = tuple(self._active_connections)
            for connection in active_connections:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            if listener is not None:
                listener.close()
            self._unlink_if_owned()

    def _unlink_if_owned(self) -> None:
        identity = self._socket_identity
        if identity is None:
            return
        try:
            metadata = os.lstat(self.socket_path)
        except FileNotFoundError:
            self._socket_identity = None
            return
        except OSError:
            # Preserve the identity so a later close() can retry cleanup after
            # a transient metadata failure.
            return
        if not (
            stat.S_ISSOCK(metadata.st_mode)
            and metadata.st_uid == self._expected_uid
            and (metadata.st_dev, metadata.st_ino) == identity
        ):
            # The path is absent or belongs to another endpoint; never unlink it.
            self._socket_identity = None
            return
        try:
            self.socket_path.unlink()
        except OSError:
            # Keep the identity for a later best-effort cleanup attempt.
            return
        self._socket_identity = None

    def __enter__(self) -> UnixIPCServer:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
