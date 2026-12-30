"""Windows Job Object containment for general managed processes.

This module deliberately applies no CPU, memory, or process-count limits. Its
only policy is kill-on-close, so it can safely contain ordinary ProcessManager
commands without inheriting isolated-worker resource limits.
"""

from __future__ import annotations

import ctypes
import os
from typing import Any, cast


class WindowsProcessTreeJob:
    """Own a kill-on-close Job Object containing one suspended process."""

    def __init__(self, pid: int) -> None:
        if os.name != "nt":
            raise OSError("Windows Job Objects are only available on Windows.")
        from ctypes import wintypes

        self._ctypes = ctypes
        self._kernel32 = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
        kernel32 = self._kernel32
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, wintypes.INT, ctypes.c_void_p, wintypes.DWORD
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        self._handle: Any = kernel32.CreateJobObjectW(None, None)
        if not self._handle:
            raise self._error("CreateJobObjectW failed")

        try:
            class BasicLimit(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_longlong),
                    ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class IoCounters(ctypes.Structure):
                _fields_ = [(name, ctypes.c_ulonglong) for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )]

            class ExtendedLimit(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", BasicLimit),
                    ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = 0x00002000
            if not kernel32.SetInformationJobObject(
                self._handle, 9, ctypes.byref(info), ctypes.sizeof(info)
            ):
                raise self._error("SetInformationJobObject failed")

            process_handle = kernel32.OpenProcess(0x0100 | 0x0001, False, pid)
            if not process_handle:
                raise self._error("OpenProcess failed")
            try:
                if not kernel32.AssignProcessToJobObject(self._handle, process_handle):
                    raise self._error("AssignProcessToJobObject failed")
            finally:
                if not kernel32.CloseHandle(process_handle):
                    raise self._error("CloseHandle(process) failed")

            self._resume_primary_thread(pid)
        except BaseException as error:
            try:
                self.close()
            except OSError as cleanup_error:
                error.add_note(f"Job Object cleanup also failed: {cleanup_error!r}")
            raise

    def _error(self, message: str) -> OSError:
        return OSError(cast(Any, self._ctypes).get_last_error(), message)

    def _resume_primary_thread(self, pid: int) -> None:
        ctypes_api = cast(Any, self._ctypes)
        from ctypes import wintypes

        kernel32 = self._kernel32
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        kernel32.Thread32First.restype = wintypes.BOOL
        kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        kernel32.Thread32Next.restype = wintypes.BOOL
        kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenThread.restype = wintypes.HANDLE
        kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
        kernel32.ResumeThread.restype = wintypes.DWORD

        class ThreadEntry32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ThreadID", wintypes.DWORD),
                ("th32OwnerProcessID", wintypes.DWORD),
                ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
            ]

        snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            raise self._error("CreateToolhelp32Snapshot failed")
        thread_handle: Any = None
        try:
            entry = ThreadEntry32()
            entry.dwSize = ctypes.sizeof(ThreadEntry32)
            found = kernel32.Thread32First(snapshot, ctypes.byref(entry))
            thread_id = None
            while found:
                if entry.th32OwnerProcessID == pid:
                    thread_id = int(entry.th32ThreadID)
                    break
                found = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
            if thread_id is None:
                raise OSError("Could not locate the suspended process primary thread.")
            thread_handle = kernel32.OpenThread(0x0002, False, thread_id)
            if not thread_handle:
                raise self._error("OpenThread failed")
        finally:
            if not kernel32.CloseHandle(snapshot):
                if thread_handle:
                    kernel32.CloseHandle(thread_handle)
                raise self._error("CloseHandle(snapshot) failed")

        try:
            previous = kernel32.ResumeThread(thread_handle)
            if previous == 0xFFFFFFFF:
                raise self._error("ResumeThread failed")
            if previous != 1:
                raise OSError(
                    "Process primary thread was not suspended exactly once "
                    f"(count={previous})."
                )
        finally:
            if not kernel32.CloseHandle(thread_handle):
                raise self._error("CloseHandle(thread) failed")

    def terminate(self) -> None:
        if self._handle and not self._kernel32.TerminateJobObject(self._handle, 1):
            raise self._error("TerminateJobObject failed")

    def close(self) -> None:
        if self._handle:
            if not self._kernel32.CloseHandle(self._handle):
                raise self._error("CloseHandle(Job Object) failed")
            self._handle = None
