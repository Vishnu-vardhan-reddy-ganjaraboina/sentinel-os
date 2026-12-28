"""Importable functions used by isolated-worker tests."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

print("fixture-import-noise")


def add(a: int, b: int) -> int:
    return a + b


def read_environment(name: str) -> str | None:
    return os.environ.get(name)


def emit_and_return(value: str) -> str:
    print("worker-output")
    print("worker-error", file=sys.stderr)
    return value


def sleep_for(seconds: float) -> str:
    time.sleep(seconds)
    return "finished"


def spawn_child_and_sleep(seconds: float) -> int:
    child = subprocess.Popen(
        [sys.executable, "-S", "-c", "import time; time.sleep(60)"]
    )
    time.sleep(seconds)
    return child.pid


def write_large_file(path: str, size: int) -> None:
    with open(path, "wb") as stream:
        stream.write(b"x" * size)



def plugin_hook(plugin_name: str) -> bool:
    return bool(plugin_name)


def plugin_echo_operation(arguments: dict[str, object]) -> dict[str, object]:
    message = str(arguments["message"])
    if message == "__crash__":
        os._exit(37)
    if message.startswith("__crash_marker__:"):
        marker = Path(message.partition(":")[2])
        marker.write_text("effect completed", encoding="ascii")
        os._exit(37)
    if message == "__sleep__":
        time.sleep(10)
    if message.startswith("__sleep_marker__:"):
        marker = Path(message.partition(":")[2])
        marker.write_text("started", encoding="ascii")
        time.sleep(10)
    if message.startswith("__revoke_marker__:"):
        marker = Path(message.partition(":")[2])
        marker.write_text("admitted", encoding="ascii")
        time.sleep(1)
    return {"echo": message}



def spawn_child_and_record_pid(pid_file: str, seconds: float) -> None:
    child = subprocess.Popen(
        [sys.executable, "-S", "-c", "import time; time.sleep(60)"]
    )
    with open(pid_file, "w", encoding="ascii") as stream:
        stream.write(str(child.pid))
    time.sleep(seconds)


def large_result(size: int) -> str:
    return "x" * size


def write_raw_stdout(size: int) -> None:
    os.write(1, b"x" * size)


def raise_with_secret(value: str) -> None:
    raise RuntimeError(value)



def current_resource_limits() -> dict[str, tuple[int, int]]:
    resource: Any = importlib.import_module("resource")

    return {
        "cpu": resource.getrlimit(resource.RLIMIT_CPU),
        "memory": resource.getrlimit(resource.RLIMIT_AS),
        "file_size": resource.getrlimit(resource.RLIMIT_FSIZE),
        "open_files": resource.getrlimit(resource.RLIMIT_NOFILE),
    }



def spawn_child_then_return(pid_file: str) -> str:
    child = subprocess.Popen(
        [sys.executable, "-S", "-c", "import time; time.sleep(60)"]
    )
    with open(pid_file, "w", encoding="ascii") as stream:
        stream.write(str(child.pid))
    return "parent-returned"
def spawn_children_until_job_limit(pid_file: str, maximum: int) -> int:
    """Spawn children until the Windows Job Object process limit is reached."""
    child_pids: list[int] = []

    for _ in range(maximum):
        try:
            child = subprocess.Popen(
                [sys.executable, "-S", "-c", "import time; time.sleep(60)"]
            )
        except OSError:
            break
        child_pids.append(child.pid)

    with open(pid_file, "w", encoding="ascii") as stream:
        stream.write("\n".join(str(pid) for pid in child_pids))

    return len(child_pids)
def diagnose_job_child_creation(pid_file: str, maximum: int) -> dict:
    from pathlib import Path
    """Record the exact error when a worker cannot create another child."""
    child_pids: list[int] = []
    failure = None

    for index in range(maximum):
        try:
            child = subprocess.Popen(
                [sys.executable, "-S", "-c", "import time; time.sleep(60)"]
            )
            child_pids.append(child.pid)
        except OSError as exc:
            failure = {
                "attempt": index + 1,
                "exception": repr(exc),
                "winerror": getattr(exc, "winerror", None),
                "errno": exc.errno,
                "filename": exc.filename,
            }
            break

    Path(pid_file).write_text(
        "\n".join(str(pid) for pid in child_pids),
        encoding="ascii",
    )

    return {
        "started": len(child_pids),
        "pids": child_pids,
        "failure": failure,
    }
def diagnose_job_accounting(maximum: int) -> dict:
    """Inspect the current worker Job Object while creating child processes."""
    import ctypes
    from ctypes import wintypes

    class BasicAccounting(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaults", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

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

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, wintypes.INT, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL

    def snapshot() -> dict:
        accounting = BasicAccounting()
        extended = ExtendedLimit()
        returned = wintypes.DWORD()

        if not kernel32.QueryInformationJobObject(
            None, 1, ctypes.byref(accounting),
            ctypes.sizeof(accounting), ctypes.byref(returned)
        ):
            raise OSError(ctypes.get_last_error(), "Job accounting query failed")

        if not kernel32.QueryInformationJobObject(
            None, 9, ctypes.byref(extended),
            ctypes.sizeof(extended), ctypes.byref(returned)
        ):
            raise OSError(ctypes.get_last_error(), "Job limit query failed")

        basic = extended.BasicLimitInformation
        return {
            "active_processes": accounting.ActiveProcesses,
            "total_processes": accounting.TotalProcesses,
            "terminated_processes": accounting.TotalTerminatedProcesses,
            "limit_flags": hex(basic.LimitFlags),
            "active_process_limit": basic.ActiveProcessLimit,
            "process_memory_limit": extended.ProcessMemoryLimit,
            "job_memory_limit": extended.JobMemoryLimit,
            "peak_job_memory": extended.PeakJobMemoryUsed,
            "peak_process_memory": extended.PeakProcessMemoryUsed,
        }

    children = []
    failure = None
    before = snapshot()

    try:
        for index in range(maximum):
            try:
                child = subprocess.Popen([
                    sys.executable, "-S", "-c", "import time; time.sleep(60)"
                ])
                children.append(child.pid)
            except OSError as exc:
                failure = {
                    "attempt": index + 1,
                    "winerror": getattr(exc, "winerror", None),
                    "errno": exc.errno,
                    "message": str(exc),
                }
                break

        at_failure = snapshot()
        return {
            "before": before,
            "children_started": len(children),
            "failure": failure,
            "at_failure": at_failure,
        }
    finally:
        # The parent worker's Job Object cleanup terminates these children.
        pass
