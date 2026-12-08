from __future__ import annotations

import time

from sentinel.control_plane.authorizer import ControlAuthorizer
from sentinel.control_plane.commands import KernelCommand
from sentinel.control_plane.context import ControlContext
from sentinel.control_plane.controller import KernelController
from sentinel.control_plane.request import ControlRequest
from sentinel.control_plane.service import ControlPlane
from sentinel.control_plane.transport_client import ControlPlaneTransportClient
from sentinel.control_plane.transport_server import ControlPlaneTransportServer
from sentinel.kernel.service_state import ServiceState


class FakeTarget:
    def __init__(self) -> None:
        self.started: list[str] = []

    def service_names(self) -> tuple[str, ...]:
        return ("alpha", "beta")

    def service_state(self, name: str) -> ServiceState:
        return ServiceState.RUNNING

    def start_service(self, name: str) -> None:
        self.started.append(name)

    def stop_service(self, name: str) -> None:
        pass

    def restart_service(self, name: str) -> None:
        pass

    def health(self) -> dict[str, object]:
        return {"healthy": True, "services": 2}


def test_remote_client_cannot_claim_automation_control() -> None:
    target = FakeTarget()

    trusted_context = ControlContext(
        caller_id="system",
        caller_type="system",
    )

    controller = KernelController(
        target=target,
        authorizer=ControlAuthorizer.from_context(trusted_context),
        context=trusted_context,
    )

    # Trusted in-process SYSTEM control must remain functional.
    internal_result = controller.execute(
        KernelCommand.SERVICE_START,
        {"service": "trusted-service"},
    )

    assert internal_result.success is True
    assert target.started == ["trusted-service"]

    server = ControlPlaneTransportServer(
        control_plane=ControlPlane(controller),
        host="127.0.0.1",
        port=0,
    )

    server.start()

    try:
        deadline = time.monotonic() + 2.0
        while not server.running:
            if time.monotonic() >= deadline:
                raise AssertionError("Control Plane server failed to start.")
            time.sleep(0.01)

        client = ControlPlaneTransportClient(
            host=server.host,
            port=server.port,
        )

        forged_request = ControlRequest(
            command=KernelCommand.SERVICE_START,
            context=ControlContext(
                caller_id="untrusted-client",
                caller_type="automation",
            ),
            data={"service": "unauthorized-service"},
        )

        result = client.execute(forged_request)

        assert result.success is False, (
            "Unauthenticated TCP client obtained CONTROL permission "
            "by claiming the automation caller type."
        )
        assert target.started == ["trusted-service"]

    finally:
        server.stop()
