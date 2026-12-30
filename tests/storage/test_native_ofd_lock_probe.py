"""Compile and exercise the Linux OFD bridge against native system headers."""

from __future__ import annotations

import ctypes
import os
import platform
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    platform.system() != "Linux",
    reason="native OFD bridge is Linux-only",
)


@pytest.fixture
def native_probe(tmp_path: Path) -> ctypes.CDLL:
    compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if compiler is None:
        pytest.skip("No C compiler is available")
    source = Path(__file__).parents[2] / "scripts" / "native" / "ofd_lock_probe.c"
    library = tmp_path / "libsentinel_ofd_probe.so"
    result = subprocess.run(
        [
            compiler,
            "-std=c11",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-fPIC",
            "-shared",
            str(source),
            "-o",
            str(library),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        if "F_OFD_SETLK" in result.stderr:
            pytest.skip(f"Compiler headers do not support OFD locks: {result.stderr}")
        pytest.fail(f"Native OFD bridge compilation failed: {result.stderr}")
    bridge = ctypes.CDLL(str(library), use_errno=True)
    bridge.sentinel_ofd_try_lock.argtypes = [
        ctypes.c_int,
        ctypes.c_int64,
        ctypes.c_int64,
        ctypes.c_int,
    ]
    bridge.sentinel_ofd_try_lock.restype = ctypes.c_int
    bridge.sentinel_ofd_unlock.argtypes = [
        ctypes.c_int,
        ctypes.c_int64,
        ctypes.c_int64,
    ]
    bridge.sentinel_ofd_unlock.restype = ctypes.c_int
    return bridge


def test_native_bridge_uses_header_defined_ofd_locking(
    native_probe: ctypes.CDLL, tmp_path: Path
) -> None:
    path = tmp_path / "native-ofd-lock"
    first = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    second = os.open(path, os.O_RDWR)
    try:
        assert native_probe.sentinel_ofd_try_lock(first, 16384, 1, 1) == 1
        assert native_probe.sentinel_ofd_try_lock(second, 16384, 1, 1) == 0
        assert native_probe.sentinel_ofd_unlock(first, 16384, 1) == 0
        assert native_probe.sentinel_ofd_try_lock(second, 16384, 1, 1) == 1
    finally:
        os.close(second)
        os.close(first)


def test_native_bridge_rejects_negative_ranges(
    native_probe: ctypes.CDLL, tmp_path: Path
) -> None:
    path = tmp_path / "native-ofd-invalid"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        assert native_probe.sentinel_ofd_try_lock(descriptor, -1, 1, 1) == -1
        assert ctypes.get_errno() != 0
        assert native_probe.sentinel_ofd_unlock(descriptor, 0, -1) == -1
        assert ctypes.get_errno() != 0
    finally:
        os.close(descriptor)
