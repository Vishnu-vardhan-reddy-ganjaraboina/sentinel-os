"""Tests for the SQLite runtime compatibility probe."""

from __future__ import annotations

import sqlite3
from typing import Any

from scripts.probe_sqlite_vfs_runtime import (
    _probe_extension_loading,
    collect_runtime_report,
)


class _FakeConnection:
    def __init__(self, *, fail_enable: bool = False) -> None:
        self.fail_enable = fail_enable
        self.enabled: list[bool] = []
        self.closed = False

    def enable_load_extension(self, enabled: bool) -> None:
        self.enabled.append(enabled)
        if self.fail_enable:
            raise sqlite3.OperationalError("not authorized")

    def close(self) -> None:
        self.closed = True


def test_extension_probe_disables_extension_loading_after_success() -> None:
    fake = _FakeConnection()

    def connect(_: str) -> Any:
        return fake

    available, error = _probe_extension_loading(connect)

    assert available is True
    assert error is None
    assert fake.enabled == [True, False]
    assert fake.closed is True


def test_extension_probe_reports_unavailable_and_closes_connection() -> None:
    fake = _FakeConnection(fail_enable=True)

    def connect(_: str) -> Any:
        return fake

    available, error = _probe_extension_loading(connect)

    assert available is False
    assert error is not None
    assert "OperationalError" in error
    assert fake.enabled == [True]
    assert fake.closed is True


def test_runtime_report_does_not_claim_vfs_is_registered() -> None:
    report = collect_runtime_report()

    assert report["sqlite_runtime_version"] == sqlite3.sqlite_version
    assert report["secure_vfs_registered"] is False
    assert report["secure_vfs_verified"] is False
    assert report["extension_loading_api_available"] in (True, False)
    assert isinstance(report["sqlite_compile_options"], list)
