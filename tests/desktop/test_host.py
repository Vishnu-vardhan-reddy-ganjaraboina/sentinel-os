from __future__ import annotations

import pytest

from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from sentinel.ui.service import UIService
from sentinel.ui.view import UIView


class FakeServer:
    def __init__(self, _path, _gateway, *, connection_timeout=5.0):
        self.connection_timeout = connection_timeout
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def serve_forever(self, stop_event):
        stop_event.wait()

    def close(self):
        self.closed = True


def make_dependencies():
    security = SecurityManager()
    identity = SecurityIdentity("desktop-owner", "Desktop Owner", {Role.USER})
    security.register_identity(
        identity,
        SecurityCredentials("desktop-owner", "test-only-secret"),
    )
    security.grant(Role.USER, Permission.READ)
    security.grant(Role.USER, Permission.WRITE)
    ui = UIService()
    ui.add_view(UIView("home"))
    ui.activate_view("home")
    return security, ui


def test_desktop_host_owns_start_and_stop_lifecycle(monkeypatch, tmp_path):
    from sentinel.desktop import host as host_module

    created = []

    def make_server(path, gateway, *, connection_timeout):
        server = FakeServer(path, gateway, connection_timeout=connection_timeout)
        created.append(server)
        return server

    security, ui = make_dependencies()
    if host_module.os.name == "nt":
        monkeypatch.setattr(host_module, "WindowsIPCServer", FakeServer)
        host = host_module.DesktopHost(
            security, ui, pipe_name=r"\\.\pipe\sentinel-test",
            connection_timeout=2,
        )
    else:
        monkeypatch.setattr(host_module, "UnixIPCServer", make_server)
        host = host_module.DesktopHost(
            security, ui, socket_path=tmp_path / "sentinel.sock",
            connection_timeout=2,
        )

    host.start()
    assert host.is_running
    server = created[0] if created else host._server
    assert server.started
    assert server.connection_timeout == (5.0 if host_module.os.name == "nt" else 2)

    host.stop()
    assert not host.is_running
    assert server.closed


def test_desktop_host_rejects_double_start(monkeypatch, tmp_path):
    from sentinel.desktop import host as host_module

    security, ui = make_dependencies()
    if host_module.os.name == "nt":
        monkeypatch.setattr(host_module, "WindowsIPCServer", FakeServer)
        host = host_module.DesktopHost(
            security, ui, pipe_name=r"\\.\pipe\sentinel-test"
        )
    else:
        monkeypatch.setattr(host_module, "UnixIPCServer", FakeServer)
        host = host_module.DesktopHost(
            security, ui, socket_path=tmp_path / "sentinel.sock"
        )
    host.start()
    try:
        with pytest.raises(host_module.DesktopHostError, match="already been started"):
            host.start()
    finally:
        host.stop()


def test_desktop_host_validates_timeout_and_endpoint(monkeypatch, tmp_path):
    from sentinel.desktop import host as host_module

    security, ui = make_dependencies()
    with pytest.raises(ValueError, match="connection_timeout"):
        if host_module.os.name == "nt":
            host_module.DesktopHost(
                security, ui, pipe_name=r"\\.\pipe\sentinel-test",
                connection_timeout=0,
            )
        else:
            host_module.DesktopHost(
                security, ui, socket_path=tmp_path / "sentinel.sock",
                connection_timeout=0,
            )
    if host_module.os.name == "nt":
        monkeypatch.setattr(host_module, "WindowsIPCServer", FakeServer)
        with pytest.raises(ValueError, match="pipe_name"):
            host_module.DesktopHost(security, ui)
        with pytest.raises(ValueError, match="socket_path"):
            host_module.DesktopHost(
                security, ui, socket_path=tmp_path / "sentinel.sock",
                pipe_name=r"\\.\pipe\sentinel-test",
            )
    else:
        monkeypatch.setattr(host_module, "UnixIPCServer", FakeServer)
        with pytest.raises(ValueError, match="socket_path"):
            host_module.DesktopHost(security, ui)


def test_desktop_host_stop_is_idempotent(monkeypatch, tmp_path):
    from sentinel.desktop import host as host_module

    security, ui = make_dependencies()
    if host_module.os.name == "nt":
        monkeypatch.setattr(host_module, "WindowsIPCServer", FakeServer)
        host = host_module.DesktopHost(
            security, ui, pipe_name=r"\\.\pipe\sentinel-test"
        )
    else:
        monkeypatch.setattr(host_module, "UnixIPCServer", FakeServer)
        host = host_module.DesktopHost(
            security, ui, socket_path=tmp_path / "sentinel.sock"
        )
    host.stop()
    host.stop()
    assert not host.is_running


def test_desktop_host_rejects_invalid_dependencies():
    from sentinel.desktop.host import DesktopHost

    with pytest.raises(TypeError, match="SecurityManager"):
        DesktopHost(object(), UIService(), socket_path="/tmp/sentinel.sock")
    with pytest.raises(TypeError, match="UIService"):
        DesktopHost(SecurityManager(), object(), socket_path="/tmp/sentinel.sock")


@pytest.mark.skipif(__import__("os").name == "nt", reason="Unix IPC integration test")
def test_desktop_host_authenticates_end_to_end_over_unix_ipc():
    import os
    import socket
    import tempfile

    from sentinel.desktop.host import DesktopHost
    from sentinel.desktop.ipc_protocol import receive_frame, send_frame
    from sentinel.security.constants import Permission, Role
    from sentinel.security.credentials import SecurityCredentials
    from sentinel.security.identity import SecurityIdentity
    from sentinel.security.manager import SecurityManager
    from sentinel.ui.service import UIService
    from sentinel.ui.view import UIView

    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("Unix-domain sockets required")

    security = SecurityManager()
    identity = SecurityIdentity("desktop-owner", "Desktop Owner", {Role.USER})
    security.register_identity(
        identity,
        SecurityCredentials("desktop-owner", "test-only-secret"),
    )
    security.grant(Role.USER, Permission.READ)
    security.grant(Role.USER, Permission.WRITE)
    session = security.create_session_for_identity(identity, ttl_seconds=300)

    ui = UIService()
    ui.add_view(UIView("home"))
    ui.add_view(UIView("settings"))
    ui.activate_view("home")

    with tempfile.TemporaryDirectory(
        prefix="s-", dir=tempfile.gettempdir()
    ) as directory:
        os.chmod(directory, 0o700)
        socket_path = __import__("pathlib").Path(directory) / "s.sock"
        host = DesktopHost(
            security, ui, socket_path=socket_path, connection_timeout=1
        )
        host.start()
        try:
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                client.settimeout(2)
                client.connect(str(socket_path))
                send_frame(
                    client,
                    {
                        "version": 1,
                        "request_id": "desktop-host-e2e",
                        "type": "request",
                        "payload": {
                            "method": "POST",
                            "path": "/v1/desktop/navigation",
                            "headers": {"Authorization": f"Bearer {session.token}"},
                            "body": {"view": "settings"},
                        },
                    },
                )
                response = receive_frame(client)
                assert response["request_id"] == "desktop-host-e2e"
                assert response["payload"]["status_code"] == 200
                assert (
                    response["payload"]["body"]["data"]["active_view"] == "settings"
                )
            finally:
                client.close()
        finally:
            host.stop()
        assert not host.is_running
        assert not socket_path.exists()
