"""Lifecycle owner for Sentinel's authenticated local desktop IPC host."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

from sentinel.agent.coordinator import AgentCoordinator
from sentinel.desktop.gateway import DesktopAPIGateway
from sentinel.memory.service import MemoryService
from sentinel.desktop.unix_server import UnixIPCServer
from sentinel.desktop.windows_server import WindowsIPCServer
from sentinel.security.manager import SecurityManager
from sentinel.ui.service import UIService
from sentinel.voice.session import VoiceSession


class DesktopHostError(RuntimeError):
    """Raised when the desktop host cannot start or stop safely."""


class DesktopHost:
    """Own the authenticated gateway, platform IPC server and serving thread.

    The host accepts an already configured SecurityManager and UIService.
    It does not create identities, credentials or bearer sessions. The
    application bootstrap must provision those through the normal security
    APIs and deliver a session token only to the trusted native client.
    """

    def __init__(
        self,
        security: SecurityManager,
        ui: UIService,
        *,
        socket_path: str | os.PathLike[str] | None = None,
        pipe_name: str | None = None,
        connection_timeout: float = 5.0,
        voice_session: VoiceSession | None = None,
        memory_service: MemoryService | None = None,
        agent_coordinator: AgentCoordinator | None = None,
    ) -> None:
        if not isinstance(security, SecurityManager):
            raise TypeError("security must be a SecurityManager")
        if not isinstance(ui, UIService):
            raise TypeError("ui must be a UIService")
        if (
            isinstance(connection_timeout, bool)
            or not isinstance(connection_timeout, (int, float))
            or not 0 < connection_timeout <= 60
        ):
            raise ValueError("connection_timeout must be greater than 0 and at most 60")

        if voice_session is not None and not isinstance(voice_session, VoiceSession):
            raise TypeError("voice_session must be a VoiceSession or None")

        self.gateway = DesktopAPIGateway(
            security, ui, voice_session, memory_service, agent_coordinator
        )
        if os.name == "nt":
            if socket_path is not None:
                raise ValueError("socket_path is not valid on Windows")
            if not isinstance(pipe_name, str) or not pipe_name:
                raise ValueError("pipe_name is required on Windows")
            self._server: Any = WindowsIPCServer(pipe_name, self.gateway)
        else:
            if pipe_name is not None:
                raise ValueError("pipe_name is only valid on Windows")
            if socket_path is None:
                raise ValueError("socket_path is required on Unix-like systems")
            self._server = UnixIPCServer(
                Path(socket_path),
                self.gateway,
                connection_timeout=connection_timeout,
            )

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._failure: BaseException | None = None
        self._lock = threading.RLock()

    @property
    def is_running(self) -> bool:
        """Whether the serving thread is currently alive."""
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def failure(self) -> BaseException | None:
        """Return an unexpected serving-loop failure without exposing secrets."""
        with self._lock:
            return self._failure

    def start(self) -> None:
        """Start the platform endpoint and its serving loop exactly once."""
        with self._lock:
            if self._thread is not None:
                raise DesktopHostError("Desktop host has already been started")
            start_server = getattr(self._server, "start", None)
            if callable(start_server):
                start_server()
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._serve,
                name="sentinel-desktop-ipc",
                daemon=True,
            )
            self._thread.start()

    def _serve(self) -> None:
        try:
            self._server.serve_forever(self._stop_event)
        except BaseException as exc:
            with self._lock:
                self._failure = exc
            self._stop_event.set()
            close_server = getattr(self._server, "close", None)
            if callable(close_server):
                close_server()

    def stop(self, *, timeout: float = 5.0) -> None:
        """Stop accepting requests and wait for the serving thread to exit."""
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not 0 < timeout <= 60
        ):
            raise ValueError("timeout must be greater than 0 and at most 60")
        with self._lock:
            thread = self._thread
            if thread is None:
                return
            self._stop_event.set()
            shutdown_server = getattr(self._server, "shutdown", None)
            if callable(shutdown_server):
                shutdown_server(self._stop_event)
            else:
                self._server.close()
        thread.join(float(timeout))
        if thread.is_alive():
            raise DesktopHostError("Desktop host did not stop before its deadline")
        with self._lock:
            self._thread = None
        if self._failure is not None:
            raise DesktopHostError(
                "Desktop host serving loop failed"
            ) from self._failure

    def __enter__(self) -> DesktopHost:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()
