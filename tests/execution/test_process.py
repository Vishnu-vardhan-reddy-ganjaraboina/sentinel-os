import sys
from typing import Any

import pytest

from sentinel.execution.exceptions import ProcessError
from sentinel.execution.process import ProcessManager
from sentinel.security.action_policy import (
    ActionAuditEvent,
    ActionPolicyError,
    ExecutionAdmissionReceipt,
    InMemoryActionAuditRecorder,
    ProposedAction,
)
from sentinel.security.identity import SecurityIdentity
from tests.security_fixtures import host_rules, identity, policy_for


def make_manager() -> ProcessManager:
    command = [sys.executable, "--version"]
    return ProcessManager(action_policy=policy_for(*host_rules(command)))


def test_process_output_is_bounded() -> None:
    command = [sys.executable, "-c", "print('x' * 1000)"]
    manager = ProcessManager(
        action_policy=policy_for(*host_rules(command)),
        max_output_bytes=24,
    )
    try:
        manager.start(command, identity=identity)
        assert manager.wait(identity=identity) == 0
        stdout, _ = manager.read_output(identity=identity)
        assert stdout.endswith("[Sentinel: output truncated]")
        assert len(stdout.splitlines()[0].encode("utf-8")) <= 24
    finally:
        manager.shutdown()


def test_read_output_records_outcome_without_prior_wait() -> None:
    command = [sys.executable, "-c", "print('captured')"]
    recorder = InMemoryActionAuditRecorder()
    policy = policy_for(*host_rules(command), audit_recorder=recorder)
    manager = ProcessManager(action_policy=policy)

    try:
        manager.start(command, identity=identity)
        stdout, stderr = manager.read_output(identity=identity)

        assert stdout.strip() == "captured"
        assert stderr == ""
        outcomes = [event for event in recorder.events if event.phase == "completed"]
        assert len(outcomes) == 1
        assert outcomes[0].detail == "exit_code:0"
    finally:
        manager.shutdown()


def test_failed_outcome_audit_can_be_retried_after_read_output(
) -> None:
    class FailFirstOutcome(InMemoryActionAuditRecorder):
        def __init__(self) -> None:
            super().__init__()
            self.failed = False

        def record(self, event: ActionAuditEvent) -> None:
            if event.phase == "completed" and not self.failed:
                self.failed = True
                raise OSError("audit temporarily unavailable")
            super().record(event)

    command = [sys.executable, "-c", "print('retryable')"]
    recorder = FailFirstOutcome()
    policy = policy_for(*host_rules(command), audit_recorder=recorder)
    manager = ProcessManager(action_policy=policy)

    try:
        manager.start(command, identity=identity)
        with pytest.raises(ActionPolicyError, match="outcome audit recording failed"):
            manager.read_output(identity=identity)

        assert manager.pid is not None
        assert manager.is_running is False
        assert manager.wait(identity=identity) == 0
        completed = [event for event in recorder.events if event.phase == "completed"]
        assert len(completed) == 1
        stdout, _ = manager.read_output(identity=identity)
        assert stdout.strip() == "retryable"
    finally:
        manager.shutdown()


def test_concurrent_outcome_recording_waits_for_single_audit_write() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    class SlowRecorder(InMemoryActionAuditRecorder):
        def __init__(self) -> None:
            super().__init__()
            self.entered = Event()
            self.release = Event()

        def record(self, event: ActionAuditEvent) -> None:
            if event.phase == "completed":
                self.entered.set()
                assert self.release.wait(timeout=5)
            super().record(event)

    command = [sys.executable, "-c", "print('once')"]
    recorder = SlowRecorder()
    policy = policy_for(*host_rules(command), audit_recorder=recorder)
    manager = ProcessManager(action_policy=policy)
    try:
        manager.start(command, identity=identity)
        assert manager.wait(identity=identity) == 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                manager._record_outcome, succeeded=True, detail="exit_code:0"
            )
            assert recorder.entered.wait(timeout=2)
            second = pool.submit(
                manager._record_outcome, succeeded=True, detail="exit_code:0"
            )
            recorder.release.set()
            first.result(timeout=5)
            second.result(timeout=5)

        completed = [event for event in recorder.events if event.phase == "completed"]
        assert len(completed) == 1
    finally:
        recorder.release.set()
        manager.shutdown()


def test_process_start_without_policy_is_rejected() -> None:
    manager = ProcessManager()

    with pytest.raises(PermissionError, match="action policy"):
        manager.start([sys.executable, "--version"], identity=identity)

    assert manager.is_running is False


def test_invalid_output_limit_is_rejected_before_receipt_issuance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "--version"]
    policy = policy_for(*host_rules(command))
    manager = ProcessManager(action_policy=policy)
    manager._max_output_bytes = 0

    def unexpected_issue(*args: Any, **kwargs: Any) -> ExecutionAdmissionReceipt:
        raise AssertionError("Invalid options must not reach receipt issuance.")

    monkeypatch.setattr(policy, "authorize_and_issue_receipt", unexpected_issue)
    with pytest.raises(ProcessError, match="valid native invocation"):
        manager.start(command, identity=identity)


def test_execution_start_audit_failure_prevents_process_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RejectExecutionStart(InMemoryActionAuditRecorder):
        def record(self, event: ActionAuditEvent) -> None:
            if event.phase == "execution_started":
                raise OSError("audit unavailable")
            super().record(event)

    command = [sys.executable, "--version"]
    policy = policy_for(
        *host_rules(command),
        audit_recorder=RejectExecutionStart(),
    )
    manager = ProcessManager(action_policy=policy)

    def unexpected_process(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Execution-start audit must precede Popen.")

    monkeypatch.setattr(
        "sentinel.execution.process.subprocess.Popen",
        unexpected_process,
    )
    with pytest.raises(ActionPolicyError, match="Execution start audit"):
        manager.start(command, identity=identity)


def test_reader_start_failure_terminates_process_and_records_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "-c", "import time; time.sleep(30)"]
    recorder = InMemoryActionAuditRecorder()
    policy = policy_for(*host_rules(command), audit_recorder=recorder)
    manager = ProcessManager(action_policy=policy)
    original_start = __import__("threading").Thread.start

    def fail_reader_start(thread: Any) -> None:
        if getattr(thread, "_target", None) == manager._drain:
            raise RuntimeError("reader thread unavailable")
        original_start(thread)

    monkeypatch.setattr(
        "sentinel.execution.process.threading.Thread.start", fail_reader_start
    )

    with pytest.raises(RuntimeError, match="reader thread unavailable"):
        manager.start(command, identity=identity)

    assert manager.is_running is False
    assert manager.pid is None
    assert manager.owner_id is None
    outcomes = [event for event in recorder.events if event.phase == "failed"]
    assert len(outcomes) == 1
    assert outcomes[0].detail == "execution_failed"
    assert [event.phase for event in recorder.events].count("execution_started") == 1


def test_different_identity_cannot_manage_another_owners_process() -> None:
    command = [sys.executable, "-c", "print('owned')"]
    manager = ProcessManager(action_policy=policy_for(*host_rules(command)))
    other = SecurityIdentity("different-owner", "Different Owner", set())
    manager.start(command, identity=identity)

    try:
        with pytest.raises(PermissionError, match="does not own"):
            manager.wait(identity=other)
        with pytest.raises(PermissionError, match="does not own"):
            manager.terminate(identity=other)
        with pytest.raises(PermissionError, match="does not own"):
            manager.read_output(identity=other)
    finally:
        manager.terminate(identity=identity)


def test_original_command_mutation_after_authorization_cannot_change_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "-c", "print('authorized')"]
    policy = policy_for(*host_rules(command))
    original_consume = policy.consume_receipt

    def mutate_then_consume(
        receipt: ExecutionAdmissionReceipt,
        identity_arg: SecurityIdentity | None,
        action: ProposedAction,
    ) -> None:
        command[:] = [sys.executable, "-c", "print('mutated')"]
        return original_consume(receipt, identity_arg, action)

    monkeypatch.setattr(policy, "consume_receipt", mutate_then_consume)
    manager = ProcessManager(action_policy=policy)
    try:
        manager.start(command, identity=identity)
        assert manager.wait(identity=identity) == 0
        stdout, _ = manager.read_output(identity=identity)
        assert stdout.strip() == "authorized"
    finally:
        manager.shutdown()


def test_authorized_output_limit_survives_manager_field_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "-c", "print('x' * 200)"]
    policy = policy_for(*host_rules(command))
    manager = ProcessManager(action_policy=policy, max_output_bytes=16)
    original_consume = policy.consume_receipt

    def mutate_then_consume(
        receipt: ExecutionAdmissionReceipt,
        identity_arg: SecurityIdentity | None,
        action: ProposedAction,
    ) -> None:
        manager._max_output_bytes = 256
        original_consume(receipt, identity_arg, action)

    monkeypatch.setattr(policy, "consume_receipt", mutate_then_consume)
    try:
        manager.start(command, identity=identity)
        assert manager.wait(identity=identity) == 0
        stdout, _ = manager.read_output(identity=identity)
        assert stdout.endswith("[Sentinel: output truncated]")
        assert len(stdout.splitlines()[0].encode("utf-8")) == 16
    finally:
        manager.shutdown()


def test_start_process() -> None:
    manager = make_manager()

    try:
        pid = manager.start(
            [sys.executable, "-c", "print('hello')"], identity=identity
        )

        assert isinstance(pid, int)
        assert manager.pid == pid
    finally:
        manager.terminate(identity=identity)


def test_wait() -> None:
    manager = make_manager()

    try:
        manager.start(
            [sys.executable, "-c", "print('hello')"], identity=identity
        )

        exit_code = manager.wait(identity=identity)

        assert exit_code == 0
    finally:
        manager.terminate(identity=identity)


def test_read_output() -> None:
    manager = make_manager()

    manager.start(
        [sys.executable, "-c", "print('hello')"], identity=identity
    )

    stdout, stderr = manager.read_output(identity=identity)

    assert "hello" in stdout
    assert stderr == ""


def test_double_start() -> None:
    manager = make_manager()

    manager.start(
        [sys.executable, "-c", "import time; time.sleep(1)"], identity=identity
    )

    with pytest.raises(ProcessError):
        manager.start([sys.executable, "--version"], identity=identity)

    manager.terminate(identity=identity)


def test_wait_without_process() -> None:
    manager = make_manager()

    with pytest.raises(ProcessError):
        manager.wait()


def test_shell_execution_is_rejected() -> None:
    with pytest.raises(ValueError, match="shell=True is not supported"):
        ProcessManager(shell=True)


def test_shutdown_is_idempotent() -> None:
    manager = make_manager()
    manager.shutdown()
    manager.shutdown()


def test_start_after_shutdown_is_rejected() -> None:
    manager = ProcessManager()
    manager.shutdown()

    with pytest.raises(ProcessError, match="shut down"):
        manager.start([sys.executable, "--version"], identity=identity)


def test_concurrent_starts_allow_only_one_process() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    manager = make_manager()
    barrier = Barrier(2)

    def start_process() -> int | None:
        barrier.wait(timeout=2)
        try:
            return manager.start(
                [sys.executable, "-c", "import time; time.sleep(1)"],
                identity=identity,
            )
        except ProcessError:
            return None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: start_process(), range(2)))

        successful = [pid for pid in results if pid is not None]
        assert len(successful) == 1
        assert manager.pid == successful[0]
    finally:
        manager.terminate(identity=identity)


def test_concurrent_wait_and_terminate() -> None:
    from threading import Event, Thread

    manager = make_manager()
    manager.start(
        [
            sys.executable,
            "-c",
            "import time; print('ready', flush=True); time.sleep(30)",
        ],
        identity=identity,
    )

    wait_started = Event()
    wait_errors: list[Exception] = []

    def wait_for_process() -> None:
        wait_started.set()
        try:
            manager.wait(identity=identity)
        except Exception as exc:
            wait_errors.append(exc)

    waiter = Thread(target=wait_for_process)
    waiter.start()

    try:
        assert wait_started.wait(timeout=2)
        manager.terminate(identity=identity)
        waiter.join(timeout=5)

        assert not waiter.is_alive(), "wait() did not finish after termination"
        assert wait_errors == []
    finally:
        manager.terminate(identity=identity)
        waiter.join(timeout=2)



def test_concurrent_terminate_calls_are_safe() -> None:
    from threading import Barrier, Thread

    manager = make_manager()
    manager.start(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        identity=identity,
    )

    barrier = Barrier(3)
    errors: list[BaseException] = []

    def terminate() -> None:
        try:
            barrier.wait(timeout=3)
            manager.terminate(identity=identity)
        except BaseException as exc:
            errors.append(exc)

    threads = [Thread(target=terminate) for _ in range(2)]

    try:
        for thread in threads:
            thread.start()

        barrier.wait(timeout=3)

        for thread in threads:
            thread.join(timeout=5)

        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        assert manager.pid is None
        assert manager.is_running is False
    finally:
        manager.terminate(identity=identity)
        for thread in threads:
            thread.join(timeout=2)


def test_process_does_not_inherit_unallowlisted_secrets(monkeypatch) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "must-not-leak")
    command = [
        sys.executable,
        "-c",
        "import os; print(os.environ.get('SENTINEL_ADMIN_SECRET', 'absent'))",
    ]
    manager = ProcessManager(action_policy=policy_for(*host_rules(command)))
    try:
        manager.start(command, identity=identity)
        assert manager.wait(identity=identity) == 0
        stdout, _ = manager.read_output(identity=identity)
        assert stdout.strip() == "absent"
    finally:
        manager.shutdown()


@pytest.mark.skipif(
    sys.platform != "linux", reason="Linux process-group integration test"
)
def test_terminate_kills_descendant_after_parent_exits(tmp_path) -> None:
    import os
    import time

    pid_file = tmp_path / "child.pid"
    command = [
        sys.executable,
        "-c",
        "import pathlib,subprocess,sys; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))",
    ]
    manager = ProcessManager(action_policy=policy_for(*host_rules(command)))
    try:
        manager.start(command, identity=identity)
        assert manager.wait(identity=identity) == 0
        child_pid = int(pid_file.read_text(encoding="ascii"))
        manager.terminate(identity=identity)

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            stat_path = f"/proc/{child_pid}/stat"
            if os.path.exists(stat_path):
                try:
                    with open(stat_path, encoding="ascii") as stat_file:
                        state = stat_file.read().split()[2]
                except (FileNotFoundError, ProcessLookupError):
                    break
                if state == "Z":
                    break
            time.sleep(0.05)
        else:
            pytest.fail("Managed descendant remained alive after termination.")
    finally:
        manager.shutdown()



@pytest.mark.skipif(
    sys.platform != "win32", reason="Windows Job Object integration test"
)
def test_windows_job_terminates_descendant_after_parent_exits(tmp_path) -> None:
    import ctypes
    import time

    pid_file = tmp_path / "child.pid"
    command = [
        sys.executable,
        "-c",
        "import pathlib,subprocess,sys; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))",
    ]
    manager = ProcessManager(action_policy=policy_for(*host_rules(command)))
    try:
        manager.start(command, identity=identity)
        assert manager.wait(identity=identity) == 0
        child_pid = int(pid_file.read_text(encoding="ascii"))
        manager.terminate(identity=identity)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, child_pid)
            if not handle:
                break
            ctypes.windll.kernel32.CloseHandle(handle)
            time.sleep(0.05)
        else:
            pytest.fail("Managed Windows descendant remained alive after termination.")
    finally:
        manager.shutdown()
