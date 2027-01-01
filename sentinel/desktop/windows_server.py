"""Windows named-pipe server for the authenticated desktop API gateway.

The transport authenticates the connecting Windows user before this server
reads a protocol frame. The gateway still enforces bearer-session auth and
permissions. This server handles one bounded request per pipe connection.
"""

from __future__ import annotations

import threading
from typing import Any

from sentinel.api.constants import HTTPMethod
from sentinel.api.request import APIRequest
from sentinel.desktop.ipc_protocol import (
    PROTOCOL_VERSION,
    IPCFrameError,
    receive_frame,
    send_frame,
)
from sentinel.desktop.windows_transport import (
    WindowsNamedPipeListener,
    WindowsPeerAuthenticationError,
    WindowsPipeError,
    WindowsPipeTimeoutError,
)


class WindowsIPCServerError(RuntimeError):
    """Raised when the Windows desktop IPC server cannot operate safely."""


class WindowsIPCServer:
    """Serve gateway requests over a user-restricted local named pipe."""

    def __init__(
        self,
        pipe_name: str,
        gateway: Any,
        *,
        buffer_size: int = 1_048_576,
        connection_timeout: float = 5.0,
    ) -> None:
        if not callable(getattr(gateway, "handle", None)):
            raise TypeError("gateway must provide a callable handle method.")
        self._listener = WindowsNamedPipeListener(
            pipe_name,
            buffer_size=buffer_size,
            connection_timeout=connection_timeout,
        )
        self._gateway = gateway
        self._closed = False
        self._lock = threading.RLock()

    @property
    def is_running(self) -> bool:
        """Whether the server has not been closed."""
        with self._lock:
            return not self._closed

    def serve_once(self) -> bool:
        """Accept and dispatch one authenticated request."""
        with self._lock:
            if self._closed:
                return False
        try:
            connection = self._listener.accept()
        except WindowsPeerAuthenticationError:
            return True
        except WindowsPipeTimeoutError:
            return False
        except WindowsPipeError as exc:
            with self._lock:
                if self._closed:
                    return False
            raise WindowsIPCServerError("Windows IPC listener failed.") from exc

        with connection:
            try:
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
                    APIRequest(
                        path,
                        method,
                        headers=headers,
                        body=payload["body"],
                    )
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
            except (IPCFrameError, OSError, TypeError, ValueError):
                # Malformed or interrupted requests are dropped without exposing
                # parser, OS-authentication, or internal gateway details.
                return True
        return True

    def serve_forever(self, stop_event: threading.Event) -> None:
        """Serve until stop_event is set or close() interrupts the listener."""
        if not isinstance(stop_event, threading.Event):
            raise TypeError("stop_event must be a threading.Event.")
        try:
            while not stop_event.is_set() and self.is_running:
                self.serve_once()
        finally:
            if stop_event.is_set():
                self.close()

    def close(self) -> None:
        """Close the listener and release its security descriptor."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._listener.close()

    def __enter__(self) -> WindowsIPCServer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
