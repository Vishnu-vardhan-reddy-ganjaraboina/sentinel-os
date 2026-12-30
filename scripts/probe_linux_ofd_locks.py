"""Linux-only OFD lock probe; not a SQLite VFS or production lock manager.

Uses the Linux fcntl struct flock ABI through ctypes. The probe deliberately
fails closed when the OFD commands or expected 64-bit Linux ABI are absent.
"""

from __future__ import annotations

import ctypes
import errno
import os
import platform


class _Flock(ctypes.Structure):
    """Linux 64-bit struct flock layout (x86_64 and aarch64)."""

    _fields_ = [
        ("l_type", ctypes.c_short),
        ("l_whence", ctypes.c_short),
        ("l_start", ctypes.c_longlong),
        ("l_len", ctypes.c_longlong),
        ("l_pid", ctypes.c_int),
    ]


def _commands() -> tuple[int, int]:
    machine = platform.machine().lower()
    if sys_platform() != "Linux" or machine not in {
        "x86_64",
        "amd64",
        "aarch64",
        "arm64",
    }:
        raise RuntimeError("OFD probe requires Linux x86_64 or aarch64")
    if (
        ctypes.sizeof(ctypes.c_void_p) != 8
        or ctypes.sizeof(_Flock) != 32
        or _Flock.l_start.offset != 8
        or _Flock.l_len.offset != 16
        or _Flock.l_pid.offset != 24
    ):
        raise RuntimeError("Unsupported Linux struct flock ABI layout")
    # Linux UAPI values from fcntl.h: F_OFD_SETLK and F_OFD_GETLK.
    return 37, 36


def sys_platform() -> str:
    return platform.system()


def try_ofd_lock(
    descriptor: int, start: int, length: int, *, exclusive: bool
) -> bool:
    """Attempt a non-blocking OFD byte-range lock."""
    import fcntl

    setlk, _ = _commands()
    if start < 0 or length < 0:
        raise ValueError("Lock range start and length must be non-negative")
    lock = _Flock(
        l_type=fcntl.F_WRLCK if exclusive else fcntl.F_RDLCK,
        l_whence=os.SEEK_SET,
        l_start=start,
        l_len=length,
        l_pid=0,
    )
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.fcntl(descriptor, setlk, ctypes.byref(lock))
    if result == 0:
        return True
    error = ctypes.get_errno()
    if error in {errno.EACCES, errno.EAGAIN}:
        return False
    raise OSError(error, os.strerror(error))


def unlock_ofd_region(descriptor: int, start: int, length: int) -> None:
    """Release an OFD byte-range lock."""
    import fcntl

    setlk, _ = _commands()
    if start < 0 or length < 0:
        raise ValueError("Lock range start and length must be non-negative")
    lock = _Flock(
        l_type=fcntl.F_UNLCK,
        l_whence=os.SEEK_SET,
        l_start=start,
        l_len=length,
        l_pid=0,
    )
    libc = ctypes.CDLL(None, use_errno=True)
    result = libc.fcntl(descriptor, setlk, ctypes.byref(lock))
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def ofd_locks_supported() -> bool:
    """Return whether this runtime can issue Linux OFD lock commands."""
    try:
        _commands()
    except RuntimeError:
        return False
    return True
