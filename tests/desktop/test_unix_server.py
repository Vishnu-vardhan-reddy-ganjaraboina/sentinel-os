import os
import socket
import tempfile
import threading
import time
from pathlib import Path

import pytest

from sentinel.api.constants import HTTPStatus
from sentinel.api.response import APIResponse
from sentinel.desktop.ipc_protocol import receive_frame, send_frame
from sentinel.desktop.unix_server import UnixIPCServer, UnixIPCServerError


class FakeGateway:
    def __init__(self):
        self.requests = []

    def handle(self, request):
        self.requests.append(request)
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={"path": request.path, "method": request.method.value},
        )


def short_socket_directory():
    """Use a short path for macOS's small AF_UNIX pathname limit."""
    return tempfile.TemporaryDirectory(prefix="s-", dir=tempfile.gettempdir())


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_authenticates_peer_and_dispatches_gateway_request():
    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        server = UnixIPCServer(socket_path, FakeGateway(), connection_timeout=2)
        server.start()
        assert server.is_running
        assert socket_path.exists()

        worker = threading.Thread(target=server.serve_once)
        worker.start()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(2)
            client.connect(str(socket_path))
            send_frame(
                client,
                {
                    "version": 1,
                    "request_id": "test-1",
                    "type": "request",
                    "payload": {
                        "method": "GET",
                        "path": "/v1/desktop/views",
                        "headers": {},
                        "body": None,
                    },
                },
            )
            response = receive_frame(client)
            assert response["type"] == "response"
            assert response["request_id"] == "test-1"
            assert response["payload"]["status_code"] == 200
            assert response["payload"]["body"] == {
                "path": "/v1/desktop/views",
                "method": "GET",
            }
        finally:
            client.close()
            worker.join(timeout=3)
            server.close()

        assert not worker.is_alive()
        assert not socket_path.exists()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_refuses_existing_socket_path():
    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        existing = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        existing.bind(str(socket_path))
        try:
            server = UnixIPCServer(socket_path, FakeGateway())
            with pytest.raises(UnixIPCServerError):
                server.start()
        finally:
            existing.close()
            socket_path.unlink(missing_ok=True)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_close_does_not_unlink_replaced_socket():
    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        server = UnixIPCServer(socket_path, FakeGateway())
        server.start()

        # Keep the original inode alive through its listening file descriptor.
        socket_path.unlink()
        replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            replacement.bind(str(socket_path))
            replacement_info = os.lstat(socket_path)
            server.close()
            assert socket_path.exists()
            assert os.lstat(socket_path).st_ino == replacement_info.st_ino
        finally:
            replacement.close()
            socket_path.unlink(missing_ok=True)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_retries_socket_cleanup_after_transient_lstat_failure(
    monkeypatch,
):
    from sentinel.desktop import unix_server

    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        server = UnixIPCServer(socket_path, FakeGateway())
        server.start()
        # start() canonicalizes the parent directory (notably /var -> /private/var
        # on macOS), so assert against the exact path the server now owns.
        socket_path = server.socket_path
        original_lstat = unix_server.os.lstat
        failed = False

        def fail_once(path, *args, **kwargs):
            nonlocal failed
            if Path(path) == socket_path and not failed:
                failed = True
                raise OSError("temporary metadata failure")
            return original_lstat(path, *args, **kwargs)

        monkeypatch.setattr(unix_server.os, "lstat", fail_once)
        server.close()
        assert failed
        assert socket_path.exists()

        monkeypatch.setattr(unix_server.os, "lstat", original_lstat)
        server.close()
        assert not socket_path.exists()


def test_unix_server_rejects_invalid_configuration(tmp_path):
    with pytest.raises(ValueError):
        UnixIPCServer(tmp_path / "s.sock", FakeGateway(), connection_timeout=0)
    with pytest.raises(ValueError):
        UnixIPCServer(tmp_path / "s.sock", FakeGateway(), backlog=0)
    with pytest.raises(TypeError):
        UnixIPCServer(tmp_path / "s.sock", object())


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_rejects_writable_directory_ancestor(tmp_path):
    unsafe = tmp_path / "unsafe"
    private = unsafe / "private"
    unsafe.mkdir()
    unsafe.chmod(0o777)
    try:
        server = UnixIPCServer(private / "s.sock", FakeGateway())
        with pytest.raises(UnixIPCServerError, match="ancestry"):
            server.start()
    finally:
        unsafe.chmod(0o700)



@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
@pytest.mark.parametrize(
    ("message_type", "payload"),
    [
        ("request", {"method": "GET", "path": "/v1/desktop/views"}),
        (
            "event",
            {
                "method": "GET",
                "path": "/v1/desktop/views",
                "headers": {},
                "body": None,
            },
        ),
    ],
)
def test_unix_server_rejects_invalid_messages_without_gateway_dispatch(
    message_type, payload
):
    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        gateway = FakeGateway()
        server = UnixIPCServer(socket_path, gateway, connection_timeout=2)
        server.start()
        worker = threading.Thread(target=server.serve_once)
        worker.start()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(2)
            client.connect(str(socket_path))
            send_frame(
                client,
                {
                    "version": 1,
                    "request_id": "invalid-1",
                    "type": message_type,
                    "payload": payload,
                },
            )
            assert client.recv(1) == b""
            worker.join(timeout=3)
            assert not worker.is_alive()
            assert gateway.requests == []
        finally:
            client.close()
            worker.join(timeout=3)
            server.close()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_rejects_peer_before_gateway_dispatch(monkeypatch):
    from sentinel.desktop import unix_server
    from sentinel.desktop.unix_transport import UnixPeerAuthenticationError

    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        gateway = FakeGateway()
        server = UnixIPCServer(socket_path, gateway, connection_timeout=2)
        server.start()

        def reject_peer(_connection, *, expected_uid=None):
            raise UnixPeerAuthenticationError("peer rejected")

        monkeypatch.setattr(unix_server, "verify_peer_uid", reject_peer)
        worker = threading.Thread(target=server.serve_once)
        worker.start()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(2)
            client.connect(str(socket_path))
            assert client.recv(1) == b""
            worker.join(timeout=3)
            assert not worker.is_alive()
            assert gateway.requests == []
        finally:
            client.close()
            worker.join(timeout=3)
            server.close()



@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_closes_listener_when_endpoint_validation_raises(
    monkeypatch,
):
    from sentinel.desktop import unix_server

    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"

        def reject_endpoint(*_args, **_kwargs):
            raise UnixIPCServerError("endpoint validation rejected")

        monkeypatch.setattr(unix_server, "verify_socket_path", reject_endpoint)
        server = UnixIPCServer(socket_path, FakeGateway())

        with pytest.raises(UnixIPCServerError, match="endpoint validation"):
            server.start()

        assert not server.is_running
        assert not socket_path.exists()




@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_shutdown_wakes_serve_forever_promptly():
    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        server = UnixIPCServer(
            socket_path, FakeGateway(), connection_timeout=10
        )
        server.start()
        stop_event = threading.Event()
        worker = threading.Thread(
            target=server.serve_forever, args=(stop_event,)
        )
        worker.start()
        try:
            server.shutdown(stop_event)
            worker.join(timeout=2)
            assert not worker.is_alive()
            assert stop_event.is_set()
            assert not server.is_running
            assert not socket_path.exists()
        finally:
            stop_event.set()
            server.close()
            worker.join(timeout=2)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_shutdown_is_safe_when_called_concurrently():
    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        server = UnixIPCServer(socket_path, FakeGateway(), connection_timeout=2)
        server.start()
        stop_event = threading.Event()
        workers = [
            threading.Thread(target=server.shutdown, args=(stop_event,))
            for _ in range(2)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=2)
        assert all(not worker.is_alive() for worker in workers)
        assert stop_event.is_set()
        server.close()
        assert not socket_path.exists()


def test_unix_server_serve_forever_accepts_pre_set_stop_event(tmp_path):
    server = UnixIPCServer(tmp_path / "s.sock", FakeGateway(), expected_uid=0)
    stop_event = threading.Event()
    stop_event.set()

    server.serve_forever(stop_event)

    assert not server.is_running


def test_unix_server_serve_forever_rejects_non_event(tmp_path):
    server = UnixIPCServer(tmp_path / "s.sock", FakeGateway(), expected_uid=0)

    with pytest.raises(TypeError, match="threading.Event"):
        server.serve_forever(object())


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_shutdown_interrupts_idle_accepted_client():
    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        server = UnixIPCServer(socket_path, FakeGateway(), connection_timeout=30)
        server.start()
        stop_event = threading.Event()
        worker = threading.Thread(
            target=server.serve_forever, args=(stop_event,)
        )
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        worker.start()
        try:
            client.connect(str(socket_path))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with server._lock:
                    if server._active_connections:
                        break
                time.sleep(0.01)
            else:
                pytest.fail("server did not accept the idle client")

            server.shutdown(stop_event)
            worker.join(timeout=2)

            assert not worker.is_alive()
            assert stop_event.is_set()
            assert not server.is_running
            assert not socket_path.exists()
        finally:
            client.close()
            stop_event.set()
            server.close()
            worker.join(timeout=2)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_close_interrupts_idle_accepted_client():
    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        server = UnixIPCServer(socket_path, FakeGateway(), connection_timeout=30)
        server.start()
        worker = threading.Thread(target=server.serve_once)
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        worker.start()
        try:
            client.connect(str(socket_path))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with server._lock:
                    if server._active_connections:
                        break
                time.sleep(0.01)
            else:
                pytest.fail("server did not accept the idle client")

            server.close()
            worker.join(timeout=2)

            assert not worker.is_alive()
            assert not server.is_running
            assert not socket_path.exists()
        finally:
            client.close()
            server.close()
            worker.join(timeout=2)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_unix_server_repeated_shutdown_does_not_dispatch_wakeup_connections():
    with short_socket_directory() as directory:
        socket_path = Path(directory) / "s.sock"
        gateway = FakeGateway()
        server = UnixIPCServer(socket_path, gateway, connection_timeout=10)
        server.start()
        stop_event = threading.Event()
        worker = threading.Thread(
            target=server.serve_forever, args=(stop_event,)
        )
        worker.start()
        try:
            server.shutdown(stop_event)
            server.shutdown(stop_event)
            worker.join(timeout=2)
            assert not worker.is_alive()
            assert stop_event.is_set()
            assert gateway.requests == []
            assert not server.is_running
            assert not socket_path.exists()
        finally:
            stop_event.set()
            server.close()
            worker.join(timeout=2)
