"""Fail-closed composition for the native Sentinel desktop host."""

from __future__ import annotations

import os
from collections.abc import Mapping

from sentinel.desktop.host import DesktopHost
from sentinel.security.constants import Permission, Role
from sentinel.security.production_bootstrap import create_production_security_service
from sentinel.ui.service import UIService
from sentinel.ui.view import UIView


def create_desktop_host(
    environ: Mapping[str, str] | None = None,
) -> DesktopHost:
    """Compose a production-authenticated desktop host from explicit settings.

    No development credentials, implicit endpoint, or fallback transport is
    created. The caller owns starting and stopping the returned host.
    """
    source = os.environ if environ is None else environ
    security_service = create_production_security_service(source)
    identity = security_service.get_identity("sentinel-production-admin")
    if identity is None:
        raise RuntimeError("Production desktop administrator was not provisioned.")

    # The desktop's authenticated CRUD routes require WRITE. Grant it only to
    # the explicitly provisioned administrator, using the bootstrap actor.
    security_service.grant(
        Role.ADMIN,
        {Permission.WRITE},
        actor=identity,
    )

    ui = UIService()
    ui.add_view(UIView("home"))
    ui.add_view(UIView("settings"))
    ui.activate_view("home")

    if os.name == "nt":
        pipe_name = source.get("SENTINEL_DESKTOP_PIPE", "")
        if not isinstance(pipe_name, str) or not pipe_name.strip():
            raise RuntimeError(
                "Windows desktop startup requires SENTINEL_DESKTOP_PIPE."
            )
        if source.get("SENTINEL_DESKTOP_SOCKET"):
            raise RuntimeError(
                "SENTINEL_DESKTOP_SOCKET must not be set on Windows."
            )
        return DesktopHost(security_service.security_manager, ui, pipe_name=pipe_name)

    socket_path = source.get("SENTINEL_DESKTOP_SOCKET", "")
    if not isinstance(socket_path, str) or not socket_path.strip():
        raise RuntimeError(
            "Unix desktop startup requires SENTINEL_DESKTOP_SOCKET."
        )
    if source.get("SENTINEL_DESKTOP_PIPE"):
        raise RuntimeError(
            "SENTINEL_DESKTOP_PIPE must not be set on Unix-like systems."
        )
    return DesktopHost(
        security_service.security_manager,
        ui,
        socket_path=socket_path,
    )
