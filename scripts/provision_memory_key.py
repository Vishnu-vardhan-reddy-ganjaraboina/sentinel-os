"""Provision the Sentinel encrypted-memory key in the OS keyring."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet

from sentinel.security import os_keyring

DEFAULT_SERVICE = "sentinel-os-memory-v1"
DEFAULT_USERNAME = "default"


@contextmanager
def _exclusive_file_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive cross-process lock on the current platform."""
    if os.name == "nt":
        import ctypes
        import hashlib

        identity = str(path.absolute()).casefold().encode("utf-8")
        digest = hashlib.sha256(identity).hexdigest()
        mutex_name = f"Local\\SentinelOS-Provision-{digest}"

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_wchar_p,
        ]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.ReleaseMutex.argtypes = [ctypes.c_void_p]
        kernel32.ReleaseMutex.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.CreateMutexW(None, False, mutex_name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())

        acquired = False
        try:
            result = kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
            if result not in (0x00000000, 0x00000080):
                raise ctypes.WinError(ctypes.get_last_error())
            acquired = True
            yield
        finally:
            release_error = None
            try:
                if acquired and not kernel32.ReleaseMutex(handle):
                    release_error = ctypes.WinError(ctypes.get_last_error())
            finally:
                close_succeeded = kernel32.CloseHandle(handle)
                close_error = (
                    ctypes.WinError(ctypes.get_last_error())
                    if not close_succeeded
                    else None
                )

            if release_error is not None:
                raise release_error
            if close_error is not None:
                raise close_error
        return

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink() or path.is_symlink():
        raise RuntimeError("Refusing to use a symlink as a provisioning lock.")

    import fcntl

    os.chmod(path.parent, 0o700)
    with path.open("a+b") as handle:
        os.chmod(path, 0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _provisioning_lock(service: str, username: str) -> Iterator[None]:
    """Serialize provisioning for one OS-keyring service/account pair."""
    identity = json.dumps(
        [service, username], ensure_ascii=True, separators=(",", ":")
    ).encode("ascii")
    digest = hashlib.sha256(identity).hexdigest()
    lock_path = (
        Path.home()
        / ".sentinel-os"
        / "locks"
        / f"memory-key-{digest}.lock"
    )

    with _exclusive_file_lock(lock_path):
        yield


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", default=DEFAULT_SERVICE)
    parser.add_argument("--username", default=DEFAULT_USERNAME)
    args = parser.parse_args()

    try:
        import keyring

        backend = keyring.get_keyring()
        os_keyring.require_supported_os_keyring_backend(backend)

        with _provisioning_lock(args.service, args.username):
            if keyring.get_password(args.service, args.username) is not None:
                raise RuntimeError(
                    "A memory key already exists. Refusing to overwrite it; "
                    "overwriting would make existing encrypted memory unreadable."
                )

            key = Fernet.generate_key().decode("ascii")
            keyring.set_password(args.service, args.username, key)
            stored = keyring.get_password(args.service, args.username)
            if stored != key:
                raise RuntimeError(
                    "Keyring verification failed after provisioning."
                )
    except Exception as exc:
        print(f"Memory key provisioning failed: {exc}", file=sys.stderr)
        return 1

    print(
        "Encrypted-memory key provisioned and verified in the OS keyring. "
        "The key was not displayed."
    )
    print(f"Service: {args.service}")
    print(f"Username: {args.username}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
