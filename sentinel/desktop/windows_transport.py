"""Windows named-pipe transport primitives for authenticated desktop IPC.

The server endpoint is protected by a protected DACL granting access only to
the current user and LocalSystem, rejects remote clients, and authenticates
the connected client's effective token SID before application data is read.
This module does not authenticate an executable or replace gateway bearer auth.
"""

from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from typing import Any

if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    # Explicit pointer-sized return types are mandatory on 64-bit Windows;
    # ctypes otherwise defaults to c_int and truncates HANDLE values.
    _kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    _kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _kernel32.ConnectNamedPipe.restype = wintypes.BOOL
    _kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    _kernel32.DisconnectNamedPipe.restype = wintypes.BOOL
    _kernel32.SetNamedPipeHandleState.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    _kernel32.SetNamedPipeHandleState.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.GetCurrentThread.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)
    ]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.OpenThreadToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _advapi32.OpenThreadToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)
    ]
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = (
        wintypes.BOOL
    )
    _advapi32.ImpersonateNamedPipeClient.argtypes = [wintypes.HANDLE]
    _advapi32.ImpersonateNamedPipeClient.restype = wintypes.BOOL
    _advapi32.RevertToSelf.argtypes = []
    _advapi32.RevertToSelf.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.ConnectNamedPipe.restype = wintypes.BOOL
    _kernel32.DisconnectNamedPipe.restype = wintypes.BOOL
    _kernel32.SetNamedPipeHandleState.restype = wintypes.BOOL
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.OpenThreadToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = (
        wintypes.BOOL
    )
    _advapi32.ImpersonateNamedPipeClient.restype = wintypes.BOOL
    _advapi32.RevertToSelf.restype = wintypes.BOOL
else:
    _kernel32 = None
    _advapi32 = None

ERROR_ACCESS_DENIED = 5
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_BUSY = 231
ERROR_PIPE_CONNECTED = 535
ERROR_PIPE_LISTENING = 536
ERROR_NO_TOKEN = 1008
ERROR_INSUFFICIENT_BUFFER = 122
TOKEN_QUERY = 0x0008
TOKEN_USER = 1
SECURITY_DESCRIPTOR_REVISION = 1
PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_NOWAIT = 0x00000001
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PIPE_UNLIMITED_INSTANCES = 255
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class WindowsPipeError(OSError):
    """Raised when a Windows named-pipe operation fails closed."""


class WindowsPeerAuthenticationError(PermissionError):
    """Raised when the connected pipe client's Windows identity is rejected."""


class WindowsPipeTimeoutError(WindowsPipeError):
    """Raised when no named-pipe client connects before the accept deadline."""


def _require_windows() -> None:
    if os.name != "nt" or _kernel32 is None or _advapi32 is None:
        raise WindowsPipeError("Windows named pipes are available only on Windows.")


def _raise_last_error(message: str) -> None:
    code = ctypes.get_last_error()  # type: ignore[attr-defined]
    raise WindowsPipeError(code, message)


def _token_user_sid(token: wintypes.HANDLE) -> str:
    """Return a token's TokenUser SID as a canonical string."""
    assert _advapi32 is not None
    needed = wintypes.DWORD()
    _advapi32.GetTokenInformation(
        token, TOKEN_USER, None, 0, ctypes.byref(needed)
    )
    if needed.value < ctypes.sizeof(ctypes.c_void_p) or needed.value > 65536:
        _raise_last_error("Unable to determine token user information size.")
    buffer = ctypes.create_string_buffer(needed.value)
    if not _advapi32.GetTokenInformation(
        token, TOKEN_USER, buffer, needed, ctypes.byref(needed)
    ):
        _raise_last_error("Unable to read token user information.")

    # TOKEN_USER begins with SID_AND_ATTRIBUTES; its first member is a SID*.
    sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents.value
    if not sid_pointer:
        raise WindowsPeerAuthenticationError("Token user SID is unavailable.")
    sid_text = wintypes.LPWSTR()
    if not _advapi32.ConvertSidToStringSidW(
        ctypes.c_void_p(sid_pointer), ctypes.byref(sid_text)
    ):
        _raise_last_error("Unable to convert token SID.")
    try:
        value = sid_text.value
        if value is None:
            raise WindowsPeerAuthenticationError(
                "Token SID conversion returned no value."
            )
        return value
    finally:
        _kernel32.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p))


def current_user_sid() -> str:
    """Return the SID of the process' effective user token."""
    _require_windows()
    assert _kernel32 is not None
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(
        _kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
    ):
        _raise_last_error("Unable to open current process token.")
    try:
        return _token_user_sid(token)
    finally:
        _kernel32.CloseHandle(token)


def _security_attributes_for_sid(sid: str) -> tuple[Any, ctypes.c_void_p]:
    """Build a protected DACL for SYSTEM and the exact current-user SID."""
    _require_windows()
    assert _advapi32 is not None
    # D:P protects the DACL from inherited grants. No broad Users/Everyone ACE.
    sddl = f"D:P(A;;GA;;;SY)(A;;GA;;;{sid})"
    descriptor = ctypes.c_void_p()
    size = wintypes.DWORD()
    if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, SECURITY_DESCRIPTOR_REVISION, ctypes.byref(descriptor), ctypes.byref(size)
    ):
        _raise_last_error("Unable to create the named-pipe security descriptor.")

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    attributes = SECURITY_ATTRIBUTES(
        ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, False
    )
    return attributes, descriptor


def _close_security_descriptor(descriptor: ctypes.c_void_p) -> None:
    if _kernel32 is not None and descriptor:
        _kernel32.LocalFree(descriptor)


class WindowsPipeStream:
    """Small socket-like byte stream adapter over a connected pipe handle."""

    def __init__(
        self, handle: wintypes.HANDLE, *, prefetched: bytes = b""
    ) -> None:
        self._handle = handle
        self._lock = threading.Lock()
        self._closed = False
        self._prefetched = bytearray(prefetched)

    def recv(self, size: int) -> bytes:
        if type(size) is not int or size <= 0:
            raise ValueError("size must be a positive integer.")
        with self._lock:
            if self._closed:
                return b""
            if self._prefetched:
                chunk = bytes(self._prefetched[:size])
                del self._prefetched[:size]
                return chunk
            buffer = ctypes.create_string_buffer(size)
            read = wintypes.DWORD()
            if not _kernel32.ReadFile(
                self._handle, buffer, size, ctypes.byref(read), None
            ):
                code = ctypes.get_last_error()  # type: ignore[attr-defined]
                if code == ERROR_BROKEN_PIPE:
                    return b""
                raise WindowsPipeError(code, "Named-pipe read failed.")
            return buffer.raw[: read.value]

    def sendall(self, data: bytes) -> None:
        if not isinstance(data, bytes):
            raise TypeError("data must be bytes.")
        offset = 0
        with self._lock:
            if self._closed:
                raise WindowsPipeError("Named pipe is closed.")
            while offset < len(data):
                written = wintypes.DWORD()
                chunk = data[offset:]
                buffer = ctypes.create_string_buffer(chunk)
                if not _kernel32.WriteFile(
                    self._handle, buffer, len(chunk), ctypes.byref(written), None
                ):
                    _raise_last_error("Named-pipe write failed.")
                if written.value == 0:
                    raise WindowsPipeError("Named-pipe write made no progress.")
                offset += written.value

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            _kernel32.CloseHandle(self._handle)

    def __enter__(self) -> WindowsPipeStream:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class WindowsNamedPipeListener:
    """Create one authenticated local named-pipe instance at a time."""

    def __init__(
        self,
        name: str,
        *,
        buffer_size: int = 1_048_576,
        connection_timeout: float = 5.0,
    ) -> None:
        _require_windows()
        if not isinstance(name, str) or not name.startswith("\\\\.\\pipe\\"):
            raise ValueError(r"name must be a local \\\.\\pipe\\ path.")
        if type(buffer_size) is not int or not 4096 <= buffer_size <= 1_048_576:
            raise ValueError("buffer_size must be between 4096 and 1048576.")
        if (
            isinstance(connection_timeout, bool)
            or not isinstance(connection_timeout, (int, float))
            or not 0 < connection_timeout <= 60
        ):
            raise ValueError(
                "connection_timeout must be greater than 0 and at most 60."
            )
        self.name = name
        self.buffer_size = buffer_size
        self.connection_timeout = float(connection_timeout)
        self._sid = current_user_sid()
        self._attributes, self._descriptor = _security_attributes_for_sid(self._sid)
        self._handle: wintypes.HANDLE | None = None
        self._lock = threading.Lock()
        # Serialize native operations against close(); closing a HANDLE while
        # another thread is inside ConnectNamedPipe is an unsafe race.
        self._handle_io_lock = threading.Lock()
        self._closed = False
        self._first_instance = True

    def accept(self) -> WindowsPipeStream:
        """Wait for one local client, then authenticate its token before returning."""
        _require_windows()
        with self._lock:
            if self._closed:
                raise WindowsPipeError("Named-pipe listener is closed.")
            handle = _kernel32.CreateNamedPipeW(
                self.name,
                PIPE_ACCESS_DUPLEX
                | (FILE_FLAG_FIRST_PIPE_INSTANCE if self._first_instance else 0),
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_NOWAIT
                | PIPE_REJECT_REMOTE_CLIENTS,
                PIPE_UNLIMITED_INSTANCES,
                self.buffer_size,
                self.buffer_size,
                0,
                ctypes.byref(self._attributes),
            )
            if handle == INVALID_HANDLE_VALUE:
                _raise_last_error("Unable to create secured named-pipe instance.")
            self._handle = handle
            self._first_instance = False

        # PIPE_NOWAIT makes ConnectNamedPipe pollable, so both close() and the
        # finite deadline can interrupt an idle accept without a blocked thread.
        deadline = time.monotonic() + self.connection_timeout
        while True:
            with self._handle_io_lock:
                with self._lock:
                    if self._closed or self._handle != handle:
                        raise WindowsPipeError("Named-pipe listener was closed.")
                connected = _kernel32.ConnectNamedPipe(handle, None)
                code = (
                    0
                    if connected
                    else ctypes.get_last_error()  # type: ignore[attr-defined]
                )
            if connected or code == ERROR_PIPE_CONNECTED:
                break
            if code == ERROR_PIPE_LISTENING:
                if time.monotonic() >= deadline:
                    with self._handle_io_lock:
                        with self._lock:
                            closed = self._closed or self._handle != handle
                            if self._handle == handle:
                                self._handle = None
                        _kernel32.CloseHandle(handle)
                    if closed:
                        raise WindowsPipeError("Named-pipe listener was closed.")
                    raise WindowsPipeTimeoutError(
                        "Timed out waiting for a named-pipe client."
                    )
                wait_time = min(0.05, max(0.0, deadline - time.monotonic()))
                threading.Event().wait(wait_time)
                continue
            with self._handle_io_lock:
                with self._lock:
                    closed = self._closed or self._handle != handle
                    if self._handle == handle:
                        self._handle = None
                _kernel32.CloseHandle(handle)
            if closed:
                raise WindowsPipeError("Named-pipe listener was closed.")
            raise WindowsPipeError(code, "Named-pipe connection failed.")

        mode = wintypes.DWORD(PIPE_READMODE_BYTE | PIPE_WAIT)
        if not _kernel32.SetNamedPipeHandleState(
            handle, ctypes.byref(mode), None, None
        ):
            code = ctypes.get_last_error()  # type: ignore[attr-defined]
            _kernel32.DisconnectNamedPipe(handle)
            _kernel32.CloseHandle(handle)
            with self._lock:
                if self._handle == handle:
                    self._handle = None
            raise WindowsPipeError(code, "Unable to configure connected pipe mode.")

        # Windows associates a pipe client's impersonation context with the
        # last message read by the server. Read only the first protocol byte
        # before impersonating; preserve it for the framed-protocol consumer.
        prefetch = ctypes.create_string_buffer(1)
        prefetched_count = wintypes.DWORD()
        if not _kernel32.ReadFile(
            handle, prefetch, 1, ctypes.byref(prefetched_count), None
        ) or prefetched_count.value != 1:
            code = ctypes.get_last_error()  # type: ignore[attr-defined]
            _kernel32.DisconnectNamedPipe(handle)
            _kernel32.CloseHandle(handle)
            with self._lock:
                if self._handle == handle:
                    self._handle = None
            raise WindowsPipeError(
                code, "Unable to read named-pipe authentication preamble."
            )

        try:
            self._verify_connected_client(handle)
        except Exception:
            _kernel32.DisconnectNamedPipe(handle)
            _kernel32.CloseHandle(handle)
            with self._lock:
                if self._handle == handle:
                    self._handle = None
            raise

        with self._lock:
            if self._closed:
                _kernel32.DisconnectNamedPipe(handle)
                _kernel32.CloseHandle(handle)
                self._handle = None
                raise WindowsPipeError("Named-pipe listener closed during accept.")
            self._handle = None
        return WindowsPipeStream(handle, prefetched=prefetch.raw[:1])

    def _verify_connected_client(self, handle: wintypes.HANDLE) -> None:
        """Impersonate the peer and compare its effective TokenUser SID."""
        if not _advapi32.ImpersonateNamedPipeClient(handle):
            _raise_last_error("Unable to impersonate named-pipe client.")
        token = wintypes.HANDLE()
        authenticated = False
        try:
            if not _advapi32.OpenThreadToken(
                _kernel32.GetCurrentThread(), TOKEN_QUERY, True, ctypes.byref(token)
            ):
                _raise_last_error("Unable to open impersonated client token.")
            peer_sid = _token_user_sid(token)
            if peer_sid != self._sid:
                raise WindowsPeerAuthenticationError(
                    "Named-pipe client user SID is not authorized."
                )
            authenticated = True
        finally:
            if token:
                _kernel32.CloseHandle(token)
            if not _advapi32.RevertToSelf():
                # A failed revert is fatal: never return a stream while the
                # server thread may still be impersonating an untrusted client.
                raise WindowsPeerAuthenticationError(
                    "Failed to revert named-pipe client impersonation."
                )
        if not authenticated:
            raise WindowsPeerAuthenticationError("Named-pipe client was rejected.")

    def close(self) -> None:
        with self._lock:
            self._closed = True
            handle = self._handle
            self._handle = None
        if handle:
            with self._handle_io_lock:
                _kernel32.DisconnectNamedPipe(handle)
                _kernel32.CloseHandle(handle)
        _close_security_descriptor(self._descriptor)
        self._descriptor = ctypes.c_void_p()


class WindowsNamedPipeClient:
    """Connect to a local named pipe using the shared framed byte protocol."""

    def __init__(self, name: str) -> None:
        _require_windows()
        if not isinstance(name, str) or not name.startswith("\\\\.\\pipe\\"):
            raise ValueError(r"name must be a local \\\.\\pipe\\ path.")
        self.name = name

    def connect(self) -> WindowsPipeStream:
        handle = _kernel32.CreateFileW(
            self.name,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if handle == INVALID_HANDLE_VALUE:
            _raise_last_error("Unable to connect to Sentinel named pipe.")
        mode = wintypes.DWORD(PIPE_READMODE_BYTE | PIPE_WAIT)
        if not _kernel32.SetNamedPipeHandleState(
            handle, ctypes.byref(mode), None, None
        ):
            _kernel32.CloseHandle(handle)
            _raise_last_error("Unable to configure named-pipe byte mode.")
        return WindowsPipeStream(handle)
