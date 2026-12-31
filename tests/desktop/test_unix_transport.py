import socket
import struct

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
        if self.credentials is None:
            return b""
        return self.credentials


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux SO_PEERCRED required")
def test_verify_peer_uid_accepts_matching_kernel_uid():
    uid = 1201
    peer = FakePeerSocket(struct.pack("3i", 77, uid, 1201))

    assert verify_peer_uid(peer, expected_uid=uid) == uid


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux SO_PEERCRED required")
def test_verify_peer_uid_rejects_different_uid():
    peer = FakePeerSocket(struct.pack("3i", 77, 1202, 1201))

    with pytest.raises(UnixPeerAuthenticationError):
        verify_peer_uid(peer, expected_uid=1201)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux SO_PEERCRED required")
def test_verify_peer_uid_rejects_malformed_kernel_credentials():
    with pytest.raises(UnixPeerAuthenticationError):
        verify_peer_uid(FakePeerSocket(b"bad"), expected_uid=1201)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux SO_PEERCRED required")
def test_verify_peer_uid_fails_closed_when_kernel_query_fails():
    peer = FakePeerSocket(error=OSError("credential query failed"))

    with pytest.raises(UnixPeerAuthenticationError):
        verify_peer_uid(peer, expected_uid=1201)


def test_verify_peer_uid_rejects_invalid_expected_uid():
    with pytest.raises(ValueError):
        verify_peer_uid(FakePeerSocket(), expected_uid=-1)
    with pytest.raises(ValueError):
        verify_peer_uid(FakePeerSocket(), expected_uid=True)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux SO_PEERCRED required")
def test_verify_peer_uid_reads_credentials_from_real_socketpair():
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert verify_peer_uid(left) == __import__("os").getuid()
        assert verify_peer_uid(right) == __import__("os").getuid()
    finally:
        left.close()
        right.close()
