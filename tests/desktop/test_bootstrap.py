from __future__ import annotations

import os

import pytest

from sentinel.desktop.bootstrap import create_desktop_host
from sentinel.security.constants import Permission
from sentinel.security.credentials import SecurityCredentials


def _environment(tmp_path):
    endpoint = tmp_path / ("sentinel.pipe" if os.name == "nt" else "sentinel.sock")
    values = {
        "SENTINEL_ADMIN_USERNAME": "desktop-admin",
        "SENTINEL_ADMIN_SECRET": "test-only-secret-value",
        "SENTINEL_AUDIT_DATABASE": str(tmp_path / "audit.sqlite3"),
    }
    if os.name == "nt":
        values["SENTINEL_DESKTOP_PIPE"] = r"\\.\pipe\sentinel-bootstrap-test"
    else:
        values["SENTINEL_DESKTOP_SOCKET"] = str(endpoint)
    return values


def test_desktop_bootstrap_requires_durable_audit_path(tmp_path):
    environment = _environment(tmp_path)
    environment.pop("SENTINEL_AUDIT_DATABASE")

    with pytest.raises(RuntimeError, match="SENTINEL_AUDIT_DATABASE"):
        create_desktop_host(environment)


def test_desktop_bootstrap_rejects_relative_audit_path(tmp_path):
    environment = _environment(tmp_path)
    environment["SENTINEL_AUDIT_DATABASE"] = "relative/audit.sqlite3"

    with pytest.raises(RuntimeError, match="absolute path"):
        create_desktop_host(environment)


def test_desktop_bootstrap_requires_platform_endpoint(tmp_path):
    environment = _environment(tmp_path)
    environment.pop(
        "SENTINEL_DESKTOP_PIPE" if os.name == "nt" else "SENTINEL_DESKTOP_SOCKET"
    )

    with pytest.raises(RuntimeError, match="requires SENTINEL_DESKTOP"):
        create_desktop_host(environment)


def test_desktop_bootstrap_composes_host_and_persistent_audit(tmp_path):
    environment = _environment(tmp_path)

    host = create_desktop_host(environment)

    assert host.gateway is not None
    assert (tmp_path / "audit.sqlite3").is_file()
    session = host.gateway._security.create_session(
        SecurityCredentials("desktop-admin", "test-only-secret-value")
    )
    assert session is not None
    assert host.gateway._security.authorize_session(session, Permission.WRITE)
    assert host.gateway._security.authorize_session(session, Permission.EXECUTE)
