import os
import socket
import struct
import tempfile
from pathlib import Path

import pytest

from sentinel.desktop.unix_transport import (
    UnixPeerAuthenticationError,
    verify_peer_uid,
)


class FakePeerSocket:
    def __init__(self, credentials: bytes | None = None, error: OSError | None = None):
        self.credentials = credentials
        self.error = error

    def getsockopt(self, _level: int, _option: int, _length: int) -> bytes:
        if self.error is not None:
            raise self.error
        return self.credentials or b""


@pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED"),
    reason="Linux SO_PEERCRED required",
)
def test_verify_peer_uid_accepts_matching_kernel_uid():
    uid = 1201
    peer = FakePeerSocket(struct.pack("3i", 77, uid, 1201))

    assert verify_peer_uid(peer, expected_uid=uid) == uid


@pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED"),
    reason="Linux SO_PEERCRED required",
)
def test_verify_peer_uid_rejects_different_uid():
    peer = FakePeerSocket(struct.pack("3i", 77, 1202, 1201))

    with pytest.raises(UnixPeerAuthenticationError):
        verify_peer_uid(peer, expected_uid=1201)


@pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED"),
    reason="Linux SO_PEERCRED required",
)
def test_verify_peer_uid_rejects_malformed_kernel_credentials():
    with pytest.raises(UnixPeerAuthenticationError):
        verify_peer_uid(FakePeerSocket(b"bad"), expected_uid=1201)


@pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED"),
    reason="Linux SO_PEERCRED required",
)
def test_verify_peer_uid_fails_closed_when_kernel_query_fails():
    peer = FakePeerSocket(error=OSError("credential query failed"))

    with pytest.raises(UnixPeerAuthenticationError):
        verify_peer_uid(peer, expected_uid=1201)


def test_verify_peer_uid_rejects_invalid_expected_uid():
    with pytest.raises(ValueError):
        verify_peer_uid(FakePeerSocket(), expected_uid=-1)
    with pytest.raises(ValueError):
        verify_peer_uid(FakePeerSocket(), expected_uid=True)


@pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED"),
    reason="Linux SO_PEERCRED required",
)
def test_verify_peer_uid_reads_credentials_from_real_socketpair():
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert verify_peer_uid(left) == os.getuid()
        assert verify_peer_uid(right) == os.getuid()
    finally:
        left.close()
        right.close()


@pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"),
    reason="Unix sockets required",
)
def test_verify_socket_path_accepts_private_owned_socket():
    from sentinel.desktop.unix_transport import verify_socket_path

    with tempfile.TemporaryDirectory(prefix="sentinel-") as directory:
        path = Path(directory) / "s.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(path))
            os.chmod(path, 0o600)
            metadata = verify_socket_path(path)
            assert metadata.st_uid == os.getuid()
        finally:
            server.close()


@pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"),
    reason="Unix sockets required",
)
def test_verify_socket_path_rejects_symlink_and_permissive_mode():
    from sentinel.desktop.unix_transport import verify_socket_path

    with tempfile.TemporaryDirectory(prefix="sentinel-") as directory:
        root = Path(directory)
        path = root / "s.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(path))
            os.chmod(path, 0o666)
            with pytest.raises(UnixPeerAuthenticationError):
                verify_socket_path(path)
            os.chmod(path, 0o600)
            link = root / "l.sock"
            link.symlink_to(path)
            with pytest.raises(UnixPeerAuthenticationError):
                verify_socket_path(link)
        finally:
            server.close()


def test_verify_peer_uid_fails_closed_without_posix_uid_support(monkeypatch):
    monkeypatch.setattr(os, "getuid", None, raising=False)

    with pytest.raises(UnixPeerAuthenticationError):
        verify_peer_uid(FakePeerSocket())


@pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"),
    reason="Unix sockets required",
)
def test_verify_socket_path_fails_closed_without_posix_uid_support(
    monkeypatch, tmp_path
):
    from sentinel.desktop.unix_transport import verify_socket_path

    monkeypatch.setattr(os, "getuid", None, raising=False)

    with pytest.raises(UnixPeerAuthenticationError):
        verify_socket_path(tmp_path / "missing.sock")
