"""Unix-domain socket peer credential verification primitives.

This module verifies the operating-system user identity of a connected Unix
socket peer. It does not establish executable identity, protect message
confidentiality, or create/listen on a socket.
"""

from __future__ import annotations

import ctypes
import os
import socket
import stat
import struct
from typing import Any


class UnixPeerAuthenticationError(PermissionError):
    """Raised when a Unix socket peer cannot be authenticated."""


def _current_uid() -> int:
    """Return the current UID or fail closed on platforms without POSIX UIDs."""
    getuid = getattr(os, "getuid", None)
    if not callable(getuid):
        raise UnixPeerAuthenticationError(
            "This platform does not expose POSIX user identities."
        )
    uid = getuid()
    if type(uid) is not int or uid < 0:
        raise UnixPeerAuthenticationError("Unable to determine the current UID.")
    return uid


def verify_peer_uid(connection: Any, *, expected_uid: int | None = None) -> int:
    """Verify peer UID using kernel-provided Unix socket credentials.

    Linux uses SO_PEERCRED. macOS and other supported BSD-derived systems
    may expose getpeereid(). Unsupported platforms fail closed.
    """
    target_uid = _current_uid() if expected_uid is None else expected_uid
    if type(target_uid) is not int or target_uid < 0:
        raise ValueError("expected_uid must be a non-negative integer.")
    if not hasattr(connection, "getsockopt"):
        raise TypeError("connection must provide socket credential operations.")

    peer_uid: int
    if hasattr(socket, "SO_PEERCRED"):
        try:
            credentials = connection.getsockopt(
                socket.SOL_SOCKET,
                socket.SO_PEERCRED,
                struct.calcsize("3i"),
            )
            credential_size = struct.calcsize("3i")
            if (
                not isinstance(credentials, bytes)
                or len(credentials) != credential_size
            ):
                raise UnixPeerAuthenticationError(
                    "Kernel returned malformed peer credentials."
                )
            _pid, peer_uid, _gid = struct.unpack("3i", credentials)
        except OSError as exc:
            raise UnixPeerAuthenticationError(
                "Unable to read Unix peer credentials."
            ) from exc
    else:
        # CPython does not expose Darwin/BSD getpeereid(3) on socket objects.
        # Call the OS libc API directly; never infer identity from peer data.
        try:
            getpeereid = getattr(ctypes.CDLL(None, use_errno=True), "getpeereid", None)
            fileno = getattr(connection, "fileno", None)
            if not callable(getpeereid) or not callable(fileno):
                raise UnixPeerAuthenticationError(
                    "This platform lacks supported Unix peer credentials."
                )
            peer_uid_value = ctypes.c_uint()
            peer_gid_value = ctypes.c_uint()
            getpeereid.argtypes = [
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_uint),
                ctypes.POINTER(ctypes.c_uint),
            ]
            getpeereid.restype = ctypes.c_int
            result = getpeereid(
                fileno(), ctypes.byref(peer_uid_value), ctypes.byref(peer_gid_value)
            )
            if result != 0:
                error_number = ctypes.get_errno()
                raise OSError(error_number, os.strerror(error_number))
            peer_uid = peer_uid_value.value
        except (OSError, AttributeError, TypeError) as exc:
            raise UnixPeerAuthenticationError(
                "Unable to read Unix peer credentials."
            ) from exc

    if type(peer_uid) is not int or peer_uid != target_uid:
        raise UnixPeerAuthenticationError("Unix socket peer UID is not authorized.")
    return peer_uid


def verify_socket_path(
    path: str | os.PathLike[str], *, expected_uid: int | None = None
) -> os.stat_result:
    """Require a private, owner-controlled Unix socket filesystem entry.

    The caller must create and bind the socket inside a private directory.
    This check rejects symlinks and entries not owned by the expected UID.
    """
    target_uid = _current_uid() if expected_uid is None else expected_uid
    if type(target_uid) is not int or target_uid < 0:
        raise ValueError("expected_uid must be a non-negative integer.")
    try:
        metadata = os.lstat(path)
    except OSError as exc:
        raise UnixPeerAuthenticationError(
            "Unable to inspect Unix socket path."
        ) from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISSOCK(metadata.st_mode):
        raise UnixPeerAuthenticationError("Unix socket path is not a socket.")
    if metadata.st_uid != target_uid:
        raise UnixPeerAuthenticationError("Unix socket path has an unexpected owner.")
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        raise UnixPeerAuthenticationError("Unix socket path permissions are too broad.")
    return metadata
