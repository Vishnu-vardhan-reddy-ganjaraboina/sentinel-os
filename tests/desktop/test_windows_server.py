"""Windows named-pipe IPC integration tests."""

from __future__ import annotations

import os
import threading
import uuid

import pytest

from sentinel.api.constants import HTTPStatus
from sentinel.api.response import APIResponse
from sentinel.desktop.ipc_protocol import receive_frame, send_frame
from sentinel.desktop.windows_server import WindowsIPCServer
from sentinel.desktop.windows_transport import (
    WindowsNamedPipeClient,
    WindowsPipeError,
)


class FakeGateway:
    def __init__(self) -> None:
        self.requests = []

    def handle(self, request):
        self.requests.append(request)
        return APIResponse(
            status_code=HTTPStatus.OK,
            body={"path": request.path, "method": request.method.value},
        )


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes required")
def test_windows_named_pipe_authenticates_and_dispatches_gateway_request():
    pipe_name = rf"\\.\pipe\sentinel-test-{uuid.uuid4().hex}"
    gateway = FakeGateway()
    server = WindowsIPCServer(pipe_name, gateway)
    worker = threading.Thread(target=server.serve_once)
    worker.start()
    client = WindowsNamedPipeClient(pipe_name).connect()
    try:
        send_frame(
            client,
            {
                "version": 1,
                "request_id": "windows-test-1",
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
        assert response["request_id"] == "windows-test-1"
        assert response["payload"]["status_code"] == 200
        assert response["payload"]["body"] == {
            "path": "/v1/desktop/views",
            "method": "GET",
        }
        assert len(gateway.requests) == 1
    finally:
        client.close()
        worker.join(timeout=5)
        server.close()
    assert not worker.is_alive()


@pytest.mark.skipif(os.name == "nt", reason="Non-Windows fail-closed behavior")
def test_windows_named_pipe_listener_fails_closed_off_windows():
    from sentinel.desktop.windows_transport import WindowsNamedPipeListener

    with pytest.raises(WindowsPipeError):
        WindowsNamedPipeListener(r"\\.\pipe\sentinel-test")


@pytest.mark.skipif(os.name == "nt", reason="Non-Windows fail-closed behavior")
def test_windows_named_pipe_client_fails_closed_off_windows():
    with pytest.raises(WindowsPipeError):
        WindowsNamedPipeClient(r"\\.\pipe\sentinel-test")



@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes required")
def test_windows_named_pipe_close_interrupts_idle_accept():
    from sentinel.desktop.windows_transport import WindowsNamedPipeListener

    pipe_name = rf"\\.\pipe\sentinel-close-{uuid.uuid4().hex}"
    listener = WindowsNamedPipeListener(pipe_name)
    outcome = []

    def accept_once():
        try:
            listener.accept()
        except WindowsPipeError:
            outcome.append("closed")

    worker = threading.Thread(target=accept_once)
    worker.start()
    try:
        threading.Event().wait(0.1)
        listener.close()
        worker.join(timeout=3)
        assert not worker.is_alive()
        assert outcome == ["closed"]
    finally:
        listener.close()
        worker.join(timeout=3)

@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes required")
def test_windows_named_pipe_accept_has_finite_connection_deadline():
    from sentinel.desktop.windows_transport import (
        WindowsNamedPipeListener,
        WindowsPipeTimeoutError,
    )

    pipe_name = rf"\\.\pipe\sentinel-timeout-{uuid.uuid4().hex}"
    listener = WindowsNamedPipeListener(pipe_name, connection_timeout=0.1)
    try:
        with pytest.raises(WindowsPipeTimeoutError):
            listener.accept()
    finally:
        listener.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows named pipes required")
@pytest.mark.parametrize("timeout", [0, -1, 60.1, True, "5"])
def test_windows_named_pipe_rejects_invalid_connection_deadline(timeout):
    from sentinel.desktop.windows_transport import WindowsNamedPipeListener

    with pytest.raises(ValueError, match="connection_timeout"):
        WindowsNamedPipeListener(
            rf"\\.\pipe\sentinel-invalid-timeout-{uuid.uuid4().hex}",
            connection_timeout=timeout,
        )
