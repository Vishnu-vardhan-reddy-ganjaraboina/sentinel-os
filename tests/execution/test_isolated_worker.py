from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from sentinel.execution.exceptions import ExecutionTimeoutError, ProcessError
from sentinel.execution.isolated_worker import IsolatedWorker, WorkerLimits
from sentinel.security.action_policy import (
    ActionOrigin,
    ActionPolicyError,
    InMemoryActionAuditRecorder,
)
from tests.security_fixtures import (
    identity,
    policy_for,
    worker_policy,
    worker_rule,
)


def make_worker(**kwargs):
    kwargs.setdefault("action_policy", worker_policy())
    return IsolatedWorker(
        allowed_modules={"tests.execution.worker_fixtures"},
        **kwargs,
    )


def execute(worker, callable_ref, *args, **kwargs):
    return worker.execute(callable_ref, *args, identity=identity, **kwargs)


def test_worker_executes_allowlisted_json_callable() -> None:
    worker = make_worker()
    assert execute(worker,
        "tests.execution.worker_fixtures:add",
        19,
        23,
    ) == 42


def test_worker_rejects_module_outside_allowlist() -> None:
    worker = make_worker()
    with pytest.raises(PermissionError, match="allowlist"):
        execute(worker, "os:getcwd")


def test_worker_rejects_non_json_arguments() -> None:
    worker = make_worker()
    with pytest.raises(ProcessError, match="JSON-serializable"):
        execute(worker, "tests.execution.worker_fixtures:add", object(), 1)


def test_worker_does_not_inherit_unallowlisted_environment(monkeypatch) -> None:
    monkeypatch.setenv("SENTINEL_TEST_SECRET", "not-forwarded")

    assert execute(make_worker(),
        "tests.execution.worker_fixtures:read_environment",
        "SENTINEL_TEST_SECRET",
    ) is None


def test_worker_inherits_only_explicitly_allowlisted_environment(monkeypatch) -> None:
    monkeypatch.setenv("SENTINEL_TEST_VALUE", "explicitly-forwarded")
    worker = make_worker(environment_allowlist={"SENTINEL_TEST_VALUE"})

    assert execute(worker,
        "tests.execution.worker_fixtures:read_environment",
        "SENTINEL_TEST_VALUE",
    ) == "explicitly-forwarded"


def test_worker_rejects_local_function_reference() -> None:
    worker = make_worker()
    with pytest.raises(ValueError, match="module-level"):
        execute(worker, "tests.execution.worker_fixtures:outer.<locals>.inner")


def test_worker_enforces_wall_clock_timeout() -> None:
    worker = make_worker()
    started = time.monotonic()
    with pytest.raises(ExecutionTimeoutError):
        execute(worker,
            "tests.execution.worker_fixtures:sleep_for",
            10,
            timeout=0.2,
        )
    assert time.monotonic() - started < 5


def test_worker_terminates_descendant_after_leader_exits(tmp_path) -> None:
    worker = make_worker()
    pid_file = tmp_path / "worker-child.pid"

    assert execute(
        worker,
        "tests.execution.worker_fixtures:spawn_child_then_return",
        str(pid_file),
        timeout=5.0,
    ) == "parent-returned"

    child_pid = int(pid_file.read_text(encoding="ascii"))
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if os.name == "posix" and Path(f"/proc/{child_pid}/status").exists():
            status = Path(f"/proc/{child_pid}/status").read_text()
            state = next(
                (
                    line for line in status.splitlines()
                    if line.startswith("State:")
                ),
                "",
            )
            if "Z" in state:
                return
        elif os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [
                wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
            ]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x1000, False, child_pid)
            if handle:
                kernel32.CloseHandle(handle)
            elif ctypes.get_last_error() == 87:
                return
        else:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                return
        time.sleep(0.05)

    if os.name == "posix" and Path(f"/proc/{child_pid}/status").exists():
        status = Path(f"/proc/{child_pid}/status").read_text()
        state = next(
            (line for line in status.splitlines() if line.startswith("State:")),
            "",
        )
        if "Z" in state:
            return
    pytest.fail(
        f"Worker descendant {child_pid} survived leader-exit cleanup"
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group assertion")
def test_worker_timeout_terminates_descendant_processes() -> None:
    worker = make_worker()
    with pytest.raises(ExecutionTimeoutError):
        pid_file = Path(__file__).with_name("worker-child.pid")
        pid_file.unlink(missing_ok=True)
        try:
            execute(worker,
                "tests.execution.worker_fixtures:spawn_child_and_record_pid",
                str(pid_file),
                10,
                timeout=0.8,
            )
        finally:
            child_pid = int(pid_file.read_text()) if pid_file.exists() else None
            pid_file.unlink(missing_ok=True)
        if child_pid is not None:
            # Linux exposes zombie state through procfs. macOS has no procfs,
            # so poll signal-zero until the orphaned child has been reaped.
            status = Path(f"/proc/{child_pid}/status")
            if status.exists():
                state = next(
                    (
                        line
                        for line in status.read_text().splitlines()
                        if line.startswith("State:")
                    ),
                    "",
                )
                assert "Z" in state
            elif sys.platform == "darwin":
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.05)
                else:
                    pytest.fail(
                        "Worker descendant "
                        f"{child_pid} survived process-group termination"
                    )


def test_worker_limits_validate_positive_integers() -> None:
    with pytest.raises(ValueError, match="greater than zero"):
        WorkerLimits(memory_bytes=0)
    with pytest.raises(TypeError, match="must be an integer"):
        WorkerLimits(cpu_seconds=True)

def test_worker_rejects_oversized_results() -> None:
    worker = make_worker(limits=WorkerLimits(max_result_bytes=128))
    with pytest.raises(ProcessError, match="Worker execution failed"):
        execute(worker,
            "tests.execution.worker_fixtures:large_result",
            10000,
        )


def test_worker_bounds_raw_stdout_writes() -> None:
    worker = make_worker(limits=WorkerLimits(max_result_bytes=256))

    with pytest.raises(ProcessError, match="response exceeded"):
        execute(worker, "tests.execution.worker_fixtures:write_raw_stdout", 5_000_000)

@pytest.mark.skipif(
    os.name != "posix" or sys.platform == "darwin",
    reason="RLIMIT_AS is not enforced on macOS because shared mappings vary",
)
def test_worker_applies_os_resource_limits_before_callable() -> None:
    limits = WorkerLimits(
        cpu_seconds=7,
        memory_bytes=256 * 1024 * 1024,
        file_size_bytes=2 * 1024 * 1024,
        open_files=48,
    )
    values = execute(make_worker(limits=limits),
        "tests.execution.worker_fixtures:current_resource_limits"
    )
    assert values["cpu"][0] == 7
    assert values["memory"][0] == limits.memory_bytes
    assert values["file_size"][0] == limits.file_size_bytes
    assert values["open_files"][0] == limits.open_files


def test_worker_fails_closed_without_policy_or_identity() -> None:
    unprotected = IsolatedWorker(
        allowed_modules={"tests.execution.worker_fixtures"},
    )
    with pytest.raises(ActionPolicyError, match="requires an action policy"):
        unprotected.execute("tests.execution.worker_fixtures:add", 1, 2)

    protected = make_worker()
    with pytest.raises(ActionPolicyError, match="authenticated identity"):
        protected.execute("tests.execution.worker_fixtures:add", 1, 2)


def test_worker_policy_denial_prevents_process_creation(monkeypatch) -> None:
    audit = InMemoryActionAuditRecorder()
    policy = policy_for(audit_recorder=audit)
    worker = make_worker(action_policy=policy)
    monkeypatch.setattr(
        worker,
        "_start_worker",
        lambda **kwargs: pytest.fail("worker launched after policy denial"),
    )

    with pytest.raises(ActionPolicyError, match="No matching action rule"):
        execute(worker, "tests.execution.worker_fixtures:add", 1, 2)
    assert audit.events[-1].phase == "denied"


def test_model_origin_cannot_launch_worker_even_with_rule(monkeypatch) -> None:
    audit = InMemoryActionAuditRecorder()
    policy = policy_for(worker_rule(), audit_recorder=audit)
    worker = make_worker(action_policy=policy)
    monkeypatch.setattr(
        worker,
        "_start_worker",
        lambda **kwargs: pytest.fail("model-origin worker was launched"),
    )

    with pytest.raises(ActionPolicyError, match="Model-proposed host execution"):
        worker.execute(
            "tests.execution.worker_fixtures:add",
            1,
            2,
            identity=identity,
            origin=ActionOrigin.MODEL,
        )

    assert audit.events[-1].phase == "denied"


def test_worker_error_does_not_disclose_child_exception_message() -> None:
    policy = worker_policy()
    worker = make_worker(action_policy=policy)
    secret = "worker-private-value"

    with pytest.raises(ProcessError, match="Worker execution failed") as error:
        execute(worker, "tests.execution.worker_fixtures:raise_with_secret", secret)

    assert secret not in str(error.value)


def test_worker_rejects_oversized_request_before_policy_admission() -> None:
    audit = InMemoryActionAuditRecorder()
    policy = policy_for(worker_rule(), audit_recorder=audit)
    worker = make_worker(
        action_policy=policy,
        limits=WorkerLimits(max_request_bytes=16),
    )

    with pytest.raises(ProcessError, match="request exceeded"):
        execute(worker, "tests.execution.worker_fixtures:add", 10, 20)
    assert audit.events == ()


def test_worker_uses_captured_limits_and_environment_after_authorization(
    monkeypatch,
) -> None:
    monkeypatch.setenv("SENTINEL_TEST_VALUE", "before-admission")
    policy = worker_policy()
    worker = make_worker(
        action_policy=policy,
        environment_allowlist={"SENTINEL_TEST_VALUE"},
        limits=WorkerLimits(max_result_bytes=512),
    )
    record_started = policy.record_execution_started

    def mutate_execution_options(*args, **kwargs) -> None:
        record_started(*args, **kwargs)
        monkeypatch.setenv("SENTINEL_TEST_VALUE", "after-admission")
        worker._limits = WorkerLimits(max_result_bytes=128)

    monkeypatch.setattr(policy, "record_execution_started", mutate_execution_options)
    result = execute(
        worker,
        "tests.execution.worker_fixtures:read_environment",
        "SENTINEL_TEST_VALUE",
    )

    assert result == "before-admission"


def test_worker_policy_audits_admission_start_and_outcome() -> None:
    audit = InMemoryActionAuditRecorder()
    policy = policy_for(worker_rule(), audit_recorder=audit)
    worker = make_worker(action_policy=policy)

    assert execute(worker, "tests.execution.worker_fixtures:add", 2, 3) == 5

    assert [event.phase for event in audit.events] == [
        "authorized",
        "admission_authorized",
        "execution_started",
        "completed",
    ]
@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration test")
def test_windows_job_enforces_active_process_limit_and_kills_children(
    tmp_path, monkeypatch,
) -> None:
    import ctypes
    from ctypes import wintypes

    pid_file = tmp_path / "windows-job-child-pids.txt"

    import sentinel.execution.isolated_worker as worker_module

    job_configuration: dict[str, int] = {}
    original_init = worker_module._WindowsJob.__init__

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

    def capture_job_configuration(self, pid, limits):
        original_init(self, pid, limits)

        info = BasicLimit()
        returned = wintypes.DWORD()
        kernel32 = self._kernel32

        kernel32.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryInformationJobObject.restype = wintypes.BOOL

        ok = kernel32.QueryInformationJobObject(
            self._handle,
            2,  # JobObjectBasicLimitInformation
            ctypes.byref(info),
            ctypes.sizeof(info),
            ctypes.byref(returned),
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

        job_configuration["flags"] = info.LimitFlags
        job_configuration["active_process_limit"] = info.ActiveProcessLimit

    monkeypatch.setattr(
        worker_module._WindowsJob,
        "__init__",
        capture_job_configuration,
    )

    count = execute(
        make_worker(),
        "tests.execution.worker_fixtures:spawn_children_until_job_limit",
        str(pid_file),
        20,
    )

    # Verify the actual configuration applied to the created Windows Job Object.
    assert job_configuration["flags"] & 0x00000008, (
        "JOB_OBJECT_LIMIT_ACTIVE_PROCESS is not enabled"
    )
    assert job_configuration["active_process_limit"] == 16

    # Windows may impose additional process-creation quotas before the
    # Job Object's configured ceiling is reached.
    assert 1 <= count <= 15

    pids = [int(value) for value in pid_file.read_text().splitlines()]
    assert len(pids) == count

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
    ]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    for pid in pids:
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            error_code = ctypes.get_last_error()
            assert error_code == 87, (
                f"OpenProcess failed unexpectedly for child PID {pid}: "
                f"Windows error {error_code}"
            )
            continue

        try:
            result = kernel32.WaitForSingleObject(handle, 10_000)
            assert result == 0, (
                f"Child process {pid} did not terminate; wait result={result}"
            )
        finally:
            kernel32.CloseHandle(handle)

def test_windows_job_terminate_reports_api_failure() -> None:
    from types import SimpleNamespace

    import sentinel.execution.isolated_worker as worker_module

    class FakeKernel:
        def TerminateJobObject(self, handle, exit_code):
            assert handle == 123
            assert exit_code == 1
            return 0

    job = object.__new__(worker_module._WindowsJob)
    job._handle = 123
    job._kernel32 = FakeKernel()
    job._ctypes = SimpleNamespace(get_last_error=lambda: 5)

    with pytest.raises(OSError, match="TerminateJobObject failed") as caught:
        job.terminate()

    assert caught.value.errno == 5


def test_windows_job_close_retains_handle_when_api_fails() -> None:
    from types import SimpleNamespace

    import sentinel.execution.isolated_worker as worker_module

    class FakeKernel:
        def CloseHandle(self, handle):
            assert handle == 456
            return 0

    job = object.__new__(worker_module._WindowsJob)
    job._handle = 456
    job._kernel32 = FakeKernel()
    job._ctypes = SimpleNamespace(get_last_error=lambda: 6)

    with pytest.raises(OSError, match="CloseHandle") as caught:
        job.close()

    assert caught.value.errno == 6
    assert job._handle == 456


def test_windows_job_close_clears_handle_after_success() -> None:
    from types import SimpleNamespace

    import sentinel.execution.isolated_worker as worker_module

    class FakeKernel:
        def CloseHandle(self, handle):
            assert handle == 789
            return 1

    job = object.__new__(worker_module._WindowsJob)
    job._handle = 789
    job._kernel32 = FakeKernel()
    job._ctypes = SimpleNamespace(get_last_error=lambda: 0)

    job.close()

    assert job._handle is None


@pytest.mark.skipif(os.name != "nt", reason="Windows suspended worker startup")
@pytest.mark.parametrize("failure_stage", ["job", "resume"])
def test_windows_startup_failure_terminates_suspended_worker_and_closes_pipes(
    monkeypatch,
    failure_stage: str,
) -> None:
    import sentinel.execution.isolated_worker as worker_module

    worker = make_worker()
    processes = []
    start_worker = worker._start_worker

    def capture_worker(**kwargs):
        process = start_worker(**kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(worker, "_start_worker", capture_worker)

    def fail_startup(*_args, **_kwargs):
        raise OSError(f"simulated {failure_stage} setup failure")

    if failure_stage == "job":
        monkeypatch.setattr(worker_module, "_WindowsJob", fail_startup)
    else:
        monkeypatch.setattr(worker_module, "_resume_suspended_worker", fail_startup)

    with pytest.raises(OSError, match="simulated"):
        execute(worker, "tests.execution.worker_fixtures:add", 1, 2)

    assert len(processes) == 1
    process = processes[0]
    assert process.poll() is not None
    assert process.stdin is not None and process.stdin.closed
    assert process.stdout is not None and process.stdout.closed
    assert any(
        event.action_type == "worker"
        and event.phase == "failed"
        for event in worker.action_policy.audit_recorder.events
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object API")
def test_windows_job_assignment_failure_closes_process_and_job_handles(
    monkeypatch,
) -> None:
    import ctypes
    from unittest.mock import Mock, call

    import sentinel.execution.isolated_worker as worker_module

    kernel = type(
        "FakeKernel",
        (),
        {
            "CreateJobObjectW": Mock(return_value=101),
            "OpenProcess": Mock(return_value=202),
            "SetInformationJobObject": Mock(return_value=True),
            "AssignProcessToJobObject": Mock(return_value=False),
            "CloseHandle": Mock(return_value=True),
            "TerminateJobObject": Mock(return_value=True),
        },
    )()
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_args, **_kwargs: kernel)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5)
    monkeypatch.setattr(
        worker_module,
        "_resume_suspended_worker",
        lambda _pid: pytest.fail("unassigned worker was resumed"),
    )

    with pytest.raises(OSError, match="AssignProcessToJobObject failed"):
        worker_module._WindowsJob(303, WorkerLimits())

    assert kernel.CloseHandle.call_args_list == [call(202), call(101)]
    kernel.AssignProcessToJobObject.assert_called_once()

def test_worker_preserves_execution_error_when_cleanup_fails(monkeypatch) -> None:
    from types import SimpleNamespace

    import sentinel.execution.isolated_worker as worker_module

    process = SimpleNamespace(pid=43210)

    class FakeJob:
        def close(self) -> None:
            raise OSError("job close failure")

    job = FakeJob()
    worker = make_worker()
    original_error = RuntimeError("original execution failure")

    monkeypatch.setattr(
        worker_module,
        "os",
        SimpleNamespace(name="nt", environ=os.environ),
    )
    monkeypatch.setattr(worker_module, "_WindowsJob", lambda pid, limits: job)
    monkeypatch.setattr(worker, "_start_worker", lambda **kwargs: process)

    def fail_communication(*args, **kwargs):
        raise original_error

    def fail_termination(process, job, grace):
        raise OSError("worker termination failure")

    monkeypatch.setattr(worker, "_communicate_bounded", fail_communication)
    monkeypatch.setattr(worker, "_terminate", fail_termination)

    with pytest.raises(RuntimeError, match="original execution failure") as caught:
        execute(worker, "tests.execution.worker_fixtures:add", 1, 2)

    assert caught.value is original_error
    notes = getattr(caught.value, "__notes__", [])
    assert any("worker termination failure" in note for note in notes)
    assert any("job close failure" in note for note in notes)


def test_worker_reports_cleanup_failure_after_success(monkeypatch) -> None:
    from types import SimpleNamespace

    import sentinel.execution.isolated_worker as worker_module

    process = SimpleNamespace(pid=43211)

    class FakeJob:
        def close(self) -> None:
            raise OSError("job close failure")

    job = FakeJob()
    worker = make_worker()

    monkeypatch.setattr(
        worker_module,
        "os",
        SimpleNamespace(name="nt", environ=os.environ),
    )
    monkeypatch.setattr(worker_module, "_WindowsJob", lambda pid, limits: job)
    monkeypatch.setattr(worker, "_start_worker", lambda **kwargs: process)
    monkeypatch.setattr(
        worker,
        "_communicate_bounded",
        lambda *args, **kwargs: (b'{"ok": true, "result": 42}', False),
    )

    def fail_termination(process, job, grace):
        raise OSError("worker termination failure")

    monkeypatch.setattr(worker, "_terminate", fail_termination)

    with pytest.raises(ProcessError, match="Worker cleanup failed") as caught:
        execute(worker, "tests.execution.worker_fixtures:add", 1, 2)

    assert isinstance(caught.value.__cause__, OSError)
    assert "worker termination failure" in str(caught.value.__cause__)
    notes = getattr(caught.value, "__notes__", [])
    assert any("job close failure" in note for note in notes)

@pytest.mark.skipif(
    not Path("/proc").is_dir(),
    reason="Linux-only Bubblewrap termination/workspace integration",
)
def test_bubblewrap_workspace_retained_on_real_termination_failure(
    tmp_path, monkeypatch
):
    import shutil
    from types import SimpleNamespace

    process = SimpleNamespace(pid=43212)
    original_error = RuntimeError("original worker communication failure")
    termination_error = OSError("worker termination failure")

    worker = make_worker(
        workspace_parent=tmp_path,
        bubblewrap=True,
    )
    observed_workspaces = []
    observed_roots = []

    def fake_start_worker(**kwargs):
        workspace = kwargs["cwd"]
        package_source = kwargs["package_source"]
        observed_workspaces.append(workspace)
        observed_roots.append(package_source.parent)
        return process

    def fail_communication(*args, **kwargs):
        raise original_error

    def fail_termination(process, job, grace):
        raise termination_error

    monkeypatch.setattr(worker, "_start_worker", fake_start_worker)
    monkeypatch.setattr(worker, "_communicate_bounded", fail_communication)
    monkeypatch.setattr(worker, "_terminate", fail_termination)

    try:
        with pytest.raises(
            RuntimeError,
            match="original worker communication failure",
        ) as caught:
            execute(
                worker,
                "tests.execution.worker_fixtures:add",
                1,
                2,
            )

        assert caught.value is original_error
        assert len(observed_workspaces) == 1
        assert len(observed_roots) == 1

        workspace = observed_workspaces[0]
        root = observed_roots[0]
        package_source = root / "source"

        assert workspace == root / "workspace"
        assert workspace.is_dir()
        assert package_source.is_dir()
        assert root.is_dir()

        notes = getattr(caught.value, "__notes__", [])
        assert any("worker termination failure" in note for note in notes)
        assert any(str(root) in note for note in notes)
        assert any(
            "retained because worker termination could not be confirmed"
            in note
            for note in notes
        )
    finally:
        for root in observed_roots:
            if root.exists():
                shutil.rmtree(root)

def test_output_limit_termination_failure_is_reported_without_thread_exception(
    monkeypatch,
) -> None:
    import subprocess
    import sys

    worker = make_worker()
    termination_error = OSError("simulated termination failure")
    original_terminate = worker._terminate
    termination_calls = 0

    def fail_first_termination(process, job, grace):
        nonlocal termination_calls
        termination_calls += 1
        if termination_calls == 1:
            raise termination_error
        original_terminate(process, job, grace)

    monkeypatch.setattr(worker, "_terminate", fail_first_termination)
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import sys, time; "
                "sys.stdout.write('x' * 65536); "
                "sys.stdout.flush(); "
                "time.sleep(0.15)"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )

    try:
        with pytest.raises(
            ProcessError,
            match="Worker termination failed after output limit was exceeded",
        ) as caught:
            worker._communicate_bounded(
                process,
                b"{}",
                8,
                timeout=3.0,
                job=None,
                grace=0.1,
            )

        assert caught.value.__cause__ is termination_error
        assert process.poll() is not None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2.0)
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()


def test_worker_reports_pipe_close_failure_after_success(monkeypatch) -> None:
    from types import SimpleNamespace

    import sentinel.execution.isolated_worker as worker_module

    worker = make_worker()

    class FailingPipe:
        closed = False

        def close(self) -> None:
            raise OSError("simulated successful-path pipe close failure")

    class InertThread:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def start(self) -> None:
            pass

        def join(self, timeout=None) -> None:
            pass

        def is_alive(self) -> bool:
            return False

    process = SimpleNamespace(
        stdin=FailingPipe(),
        stdout=FailingPipe(),
        poll=lambda: 0,
        pid=12345,
    )
    monkeypatch.setattr(worker_module, "Thread", InertThread)
    monkeypatch.setattr(worker, "_terminate", lambda *_args, **_kwargs: None)

    with pytest.raises(ProcessError, match="Worker I/O cleanup failed") as caught:
        worker._communicate_bounded(
            process,
            b'{"callable":"tests.execution.worker_fixtures:add","args":[1,2],"kwargs":{}}',
            1024,
            timeout=3.0,
            job=None,
            grace=0.1,
        )

    assert sum(
        "successful-path pipe close failure" in note
        for note in caught.value.__notes__
    ) == 2


def test_worker_preserves_startup_error_when_pipe_close_fails(monkeypatch) -> None:
    from threading import Thread as RealThread
    from types import SimpleNamespace

    import sentinel.execution.isolated_worker as worker_module

    worker = make_worker()

    class FailingPipe:
        closed = False

        def close(self) -> None:
            raise OSError("simulated pipe close failure")

    class FailingThread(RealThread):
        def start(self) -> None:
            raise RuntimeError("original reader startup failure")

    process = SimpleNamespace(
        stdin=FailingPipe(),
        stdout=FailingPipe(),
        poll=lambda: None,
        pid=12345,
    )
    monkeypatch.setattr(worker_module, "Thread", FailingThread)
    monkeypatch.setattr(worker, "_terminate", lambda *_args, **_kwargs: None)

    with pytest.raises(RuntimeError, match="original reader startup failure") as caught:
        worker._communicate_bounded(
            process,
            b'{"callable":"tests.execution.worker_fixtures:add","args":[1,2],"kwargs":{}}',
            1024,
            timeout=3.0,
            job=None,
            grace=0.1,
        )

    notes = caught.value.__notes__
    assert sum("simulated pipe close failure" in note for note in notes) == 2


def test_worker_preserves_thread_start_error_when_termination_fails(
    monkeypatch,
) -> None:
    import subprocess
    from threading import Thread as RealThread

    import sentinel.execution.isolated_worker as worker_module

    worker = make_worker()
    process = subprocess.Popen(
        [sys.executable, "-S", "-c", "import time; time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=(os.name == "posix"),
    )

    class FailingThread(RealThread):
        def start(self) -> None:
            raise RuntimeError("original thread startup failure")

    def fail_termination(*_args, **_kwargs) -> None:
        raise OSError("secondary termination failure")

    monkeypatch.setattr(worker_module, "Thread", FailingThread)
    monkeypatch.setattr(worker, "_terminate", fail_termination)
    try:
        with pytest.raises(
            RuntimeError, match="original thread startup failure"
        ) as caught:
            worker._communicate_bounded(
                process,
                b'{"callable":"tests.execution.worker_fixtures:add","args":[1,2],"kwargs":{}}',
                1024,
                timeout=3.0,
                job=None,
                grace=0.1,
            )
        assert any(
            "secondary termination failure" in note
            for note in caught.value.__notes__
        )
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2.0)
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        if process.stdout is not None and not process.stdout.closed:
            process.stdout.close()


def test_worker_cleans_up_when_stdin_writer_thread_cannot_start(
    monkeypatch,
) -> None:
    import subprocess
    from threading import Thread as RealThread

    import sentinel.execution.isolated_worker as worker_module

    worker = make_worker()
    process = subprocess.Popen(
        [sys.executable, "-S", "-c", "import time; time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=(os.name == "posix"),
    )

    class FailingThread(RealThread):
        def start(self) -> None:
            raise RuntimeError("simulated writer thread startup failure")

    monkeypatch.setattr(worker_module, "Thread", FailingThread)
    try:
        with pytest.raises(RuntimeError, match="writer thread startup failure"):
            worker._communicate_bounded(
                process,
                b'{"callable":"tests.execution.worker_fixtures:add","args":[1,2],"kwargs":{}}',
                1024,
                timeout=3.0,
                job=None,
                grace=0.1,
            )
        assert process.poll() is not None
        assert process.stdin is not None and process.stdin.closed
        assert process.stdout is not None and process.stdout.closed
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2.0)
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        if process.stdout is not None and not process.stdout.closed:
            process.stdout.close()


def test_worker_cleans_up_when_stdout_reader_thread_cannot_start(
    monkeypatch,
) -> None:
    import subprocess
    from threading import Thread as RealThread

    import sentinel.execution.isolated_worker as worker_module

    worker = make_worker()
    process = subprocess.Popen(
        [sys.executable, "-S", "-c", "import time; time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=(os.name == "posix"),
    )
    starts = 0

    class FailingSecondThread(RealThread):
        def start(self) -> None:
            nonlocal starts
            starts += 1
            if starts == 2:
                raise RuntimeError("simulated reader thread startup failure")
            super().start()

    monkeypatch.setattr(worker_module, "Thread", FailingSecondThread)
    try:
        with pytest.raises(RuntimeError, match="reader thread startup failure"):
            worker._communicate_bounded(
                process,
                b'{"callable":"tests.execution.worker_fixtures:add","args":[1,2],"kwargs":{}}',
                1024,
                timeout=3.0,
                job=None,
                grace=0.1,
            )
        assert process.poll() is not None
        assert process.stdin is not None and process.stdin.closed
        assert process.stdout is not None and process.stdout.closed
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2.0)
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        if process.stdout is not None and not process.stdout.closed:
            process.stdout.close()


def test_worker_handles_child_exit_before_accepting_request() -> None:
    import subprocess

    worker = make_worker()
    process = subprocess.Popen(
        [sys.executable, "-S", "-c", "import os; os._exit(23)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )

    try:
        output, exceeded = worker._communicate_bounded(
            process,
            b'{"callable":"tests.execution.worker_fixtures:add","args":[1,2],"kwargs":{}}',
            1024,
            timeout=3.0,
            job=None,
            grace=0.1,
        )
        assert output == b""
        assert not exceeded
        assert process.wait(timeout=2.0) == 23
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2.0)
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        if process.stdout is not None and not process.stdout.closed:
            process.stdout.close()


def test_worker_rejects_success_response_without_result(monkeypatch) -> None:
    from types import SimpleNamespace

    import sentinel.execution.isolated_worker as worker_module

    worker = make_worker()
    process = SimpleNamespace(pid=43213)
    monkeypatch.setattr(
        worker_module,
        "os",
        SimpleNamespace(name="nt", environ=os.environ),
    )
    monkeypatch.setattr(worker_module, "_WindowsJob", lambda pid, limits: None)
    monkeypatch.setattr(worker, "_start_worker", lambda **kwargs: process)
    monkeypatch.setattr(
        worker,
        "_communicate_bounded",
        lambda *args, **kwargs: (b'{"ok": true}', False),
    )
    monkeypatch.setattr(worker, "_terminate", lambda *args, **kwargs: None)

    with pytest.raises(ProcessError, match="invalid protocol response"):
        execute(worker, "tests.execution.worker_fixtures:add", 1, 2)
