"""Compile and exercise the Linux OFD bridge against native system headers."""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import shutil
import subprocess
import sys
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
        assert ctypes.get_errno() == errno.EINVAL
        assert native_probe.sentinel_ofd_unlock(descriptor, 0, -1) == -1
        assert ctypes.get_errno() == errno.EINVAL
    finally:
        os.close(descriptor)



def _child_native_lock(library: Path, path: Path, start: int = 16384) -> int:
    code = (
        "import ctypes, os, sys; "
        "lib=ctypes.CDLL(sys.argv[1], use_errno=True); "
        "fn=lib.sentinel_ofd_try_lock; "
        "fn.argtypes=[ctypes.c_int,ctypes.c_int64,ctypes.c_int64,ctypes.c_int]; "
        "fn.restype=ctypes.c_int; "
        "fd=os.open(sys.argv[2],os.O_RDWR); "
        "print(fn(fd,int(sys.argv[3]),1,1)); "
        "os.close(fd)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(library), str(path), str(start)],
        check=True,
        capture_output=True,
        text=True,
    )
    return int(result.stdout.strip())


def test_native_bridge_cross_process_contention(
    native_probe: ctypes.CDLL, tmp_path: Path
) -> None:
    path = tmp_path / "native-ofd-process"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    library = Path(native_probe._name)
    try:
        assert native_probe.sentinel_ofd_try_lock(descriptor, 16384, 1, 1) == 1
        assert _child_native_lock(library, path) == 0
        assert native_probe.sentinel_ofd_unlock(descriptor, 16384, 1) == 0
        assert _child_native_lock(library, path) == 1
    finally:
        os.close(descriptor)


def test_native_bridge_duplicated_descriptor_lifetime(
    native_probe: ctypes.CDLL, tmp_path: Path
) -> None:
    path = tmp_path / "native-ofd-dup"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    duplicate = os.dup(descriptor)
    library = Path(native_probe._name)
    try:
        assert native_probe.sentinel_ofd_try_lock(descriptor, 16384, 1, 1) == 1
        os.close(descriptor)
        descriptor = -1
        assert _child_native_lock(library, path) == 0
        os.close(duplicate)
        duplicate = -1
        assert _child_native_lock(library, path) == 1
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if duplicate >= 0:
            os.close(duplicate)


def test_native_bridge_rejects_invalid_lock_mode(
    native_probe: ctypes.CDLL, tmp_path: Path
) -> None:
    path = tmp_path / "native-ofd-invalid-mode"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        assert native_probe.sentinel_ofd_try_lock(descriptor, 0, 1, 2) == -1
        assert ctypes.get_errno() == errno.EINVAL
    finally:
        os.close(descriptor)


def test_native_bridge_rejects_invalid_descriptor(
    native_probe: ctypes.CDLL,
) -> None:
    assert native_probe.sentinel_ofd_try_lock(-1, 0, 1, 1) == -1
    assert ctypes.get_errno() != 0
    assert native_probe.sentinel_ofd_unlock(-1, 0, 1) == -1
    assert ctypes.get_errno() != 0


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_native_bridge_fork_inherits_open_file_description(
    native_probe: ctypes.CDLL, tmp_path: Path
) -> None:
    path = tmp_path / "native-ofd-fork"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    read_fd, write_fd = os.pipe()
    try:
        assert native_probe.sentinel_ofd_try_lock(descriptor, 16384, 1, 1) == 1
        child = os.fork()
        if child == 0:
            try:
                os.close(read_fd)
                inherited = native_probe.sentinel_ofd_try_lock(
                    descriptor, 16384, 1, 1
                )
                independent = os.open(path, os.O_RDWR)
                try:
                    separate = native_probe.sentinel_ofd_try_lock(
                        independent, 16384, 1, 1
                    )
                finally:
                    os.close(independent)
                os.write(write_fd, b"1" if inherited == 1 and separate == 0 else b"0")
            finally:
                os.close(write_fd)
                os._exit(0)
        os.close(write_fd)
        write_fd = -1
        result = os.read(read_fd, 1)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert result == b"1"
    finally:
        os.close(read_fd)
        if write_fd >= 0:
            os.close(write_fd)
        os.close(descriptor)
