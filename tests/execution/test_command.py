import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from threading import Event, Thread
from typing import Any, cast

import pytest

from sentinel.execution.command import (
    CommandExecutor,
    CommandResult,
)
from sentinel.execution.exceptions import (
    CommandError,
    ExecutionTimeoutError,
)
from sentinel.security.action_policy import (
    ActionAuditEvent,
    ActionPolicy,
    ActionPolicyError,
    ExecutionAdmissionReceipt,
    InMemoryActionAuditRecorder,
    ProposedAction,
)
from sentinel.security.constants import Permission, Role
from sentinel.security.credentials import SecurityCredentials
from sentinel.security.identity import SecurityIdentity
from sentinel.security.manager import SecurityManager
from tests.security_fixtures import host_rules, identity, policy_for


def _isolated_policy(
    command: Sequence[str],
) -> tuple[ActionPolicy, SecurityIdentity]:
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    registered = SecurityIdentity("command-isolated", "Command Isolated", {Role.USER})
    security.register_identity(
        registered,
        SecurityCredentials("command-isolated", "test-only"),
    )
    policy = ActionPolicy(
        security,
        (host_rules(command)[0],),
        audit_recorder=InMemoryActionAuditRecorder(),
    )
    return policy, registered


def test_python_version() -> None:
    command = [sys.executable, "--version"]
    executor = CommandExecutor(action_policy=policy_for(*host_rules(command)))

    result = executor.run(
        command,
        identity=identity,
    )

    assert isinstance(result, CommandResult)
    assert result.succeeded
    assert "Python" in result.stdout or "Python" in result.stderr


def test_checked_success() -> None:
    command = [sys.executable, "--version"]
    executor = CommandExecutor(action_policy=policy_for(*host_rules(command)))

    result = executor.run_checked(
        command,
        identity=identity,
    )

    assert result.succeeded


def test_checked_failure() -> None:
    command = [sys.executable, "-c", "import sys; sys.exit(1)"]
    executor = CommandExecutor(action_policy=policy_for(*host_rules(command)))

    with pytest.raises(CommandError):
        executor.run_checked(
            command,
            identity=identity,
        )


def test_empty_command() -> None:
    executor = CommandExecutor()

    with pytest.raises(ValueError):
        executor.run([])


def test_invalid_sequence_is_rejected_before_process_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid_command = [sys.executable, "--version"]
    policy = policy_for(*host_rules(valid_command))
    executor = CommandExecutor(action_policy=policy)

    def unexpected_process(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Invalid input must not reach Popen.")

    monkeypatch.setattr(
        "sentinel.execution.command.subprocess.Popen", unexpected_process
    )
    invalid_command = cast(Sequence[str], [sys.executable, object()])
    with pytest.raises(ValueError, match="sequence of strings"):
        executor.run(invalid_command, identity=identity)


def test_execution_start_audit_failure_prevents_command_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class RejectExecutionStart(InMemoryActionAuditRecorder):
        def record(self, event: ActionAuditEvent) -> None:
            if event.phase == "execution_started":
                raise OSError("audit unavailable")
            super().record(event)

    command = [sys.executable, "--version"]
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    operator = SecurityIdentity("audit-operator", "Audit Operator", {Role.USER})
    security.register_identity(
        operator,
        SecurityCredentials("audit-operator", "test-only"),
    )
    policy = ActionPolicy(
        security,
        (host_rules(command)[0],),
        audit_recorder=RejectExecutionStart(),
    )
    executor = CommandExecutor(action_policy=policy)

    def unexpected_process(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Execution-start audit must precede Popen.")

    monkeypatch.setattr(
        "sentinel.execution.command.subprocess.Popen",
        unexpected_process,
    )
    with pytest.raises(ActionPolicyError, match="Execution start audit"):
        executor.run(command, identity=operator)


def test_invalid_timeout_is_rejected_before_receipt_issuance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "--version"]
    policy = policy_for(*host_rules(command))
    executor = CommandExecutor(action_policy=policy)
    executor._timeout = float("nan")

    def unexpected_issue(*args: Any, **kwargs: Any) -> ExecutionAdmissionReceipt:
        raise AssertionError("Invalid options must not reach receipt issuance.")

    monkeypatch.setattr(policy, "authorize_and_issue_receipt", unexpected_issue)
    with pytest.raises(ValueError, match="finite scalar"):
        executor.run(command, identity=identity)


def test_command_result_property() -> None:
    result = CommandResult(
        command=("echo",),
        returncode=0,
        stdout="ok",
        stderr="",
    )

    assert result.succeeded

def test_shell_execution_is_rejected() -> None:
    with pytest.raises(ValueError, match='shell=True is not supported'):
        CommandExecutor(shell=True)


def test_missing_policy_rejects_before_process_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_process(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Popen must not run before authorization.")

    monkeypatch.setattr(
        "sentinel.execution.command.subprocess.Popen",
        unexpected_process,
    )
    executor = CommandExecutor()
    command = [sys.executable, "--version"]

    with pytest.raises(PermissionError, match="action policy"):
        executor.run(command, identity=identity)


def test_secret_arguments_are_not_retained_in_result() -> None:
    command = [sys.executable, "-c", "print('ok')", "secret-value"]
    executor = CommandExecutor(action_policy=policy_for(*host_rules(command)))

    result = executor.run(command, identity=identity)

    assert result.command == (Path(sys.executable).resolve().name,)
    assert "secret-value" not in repr(result)


def test_original_command_mutation_after_authorization_cannot_change_execution(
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
    result = CommandExecutor(action_policy=policy).run(command, identity=identity)
    assert result.stdout.strip() == "authorized"


def test_authorized_timeout_survives_manager_field_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "--version"]
    policy, registered = _isolated_policy(command)
    executor = CommandExecutor(
        action_policy=policy,
        timeout=0.25,
        max_output_bytes=12,
    )
    original_consume = policy.consume_receipt
    observed_timeouts: list[float | None] = []

    class CompletedProcess:
        stdout = None
        stderr = None

        def wait(self, timeout: float | None = None) -> int:
            observed_timeouts.append(timeout)
            return 0

        def poll(self) -> int:
            return 0

    def mutate_then_consume(
        receipt: ExecutionAdmissionReceipt,
        identity_arg: SecurityIdentity | None,
        action: ProposedAction,
    ) -> None:
        executor._timeout = 9.0
        executor._max_output_bytes = 256
        original_consume(receipt, identity_arg, action)

    def fake_popen(*args: Any, **kwargs: Any) -> Any:
        return cast(Any, CompletedProcess())

    monkeypatch.setattr(policy, "consume_receipt", mutate_then_consume)
    monkeypatch.setattr("sentinel.execution.command.subprocess.Popen", fake_popen)
    result = executor.run(command, identity=registered)

    assert result.succeeded
    assert observed_timeouts == [0.25]


def test_authorized_output_limit_survives_manager_field_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "-c", "print('x' * 200)"]
    policy = policy_for(*host_rules(command))
    executor = CommandExecutor(action_policy=policy, max_output_bytes=16)
    original_consume = policy.consume_receipt

    def mutate_then_consume(
        receipt: ExecutionAdmissionReceipt,
        identity_arg: SecurityIdentity | None,
        action: ProposedAction,
    ) -> None:
        executor._max_output_bytes = 256
        original_consume(receipt, identity_arg, action)

    monkeypatch.setattr(policy, "consume_receipt", mutate_then_consume)
    result = executor.run(command, identity=identity)

    assert result.stdout.endswith("[Sentinel: output truncated]")
    assert len(result.stdout.splitlines()[0].encode("utf-8")) == 16


def test_path_change_after_authorization_cannot_change_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable_name = (
        Path(sys.executable).stem
        if sys.platform == "win32"
        else Path(sys.executable).name
    )
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent))
    captured_path = os.environ["PATH"]
    command = [
        executable_name,
        "-c",
        "import os,sys; print(sys.executable); print(os.environ['PATH'])",
    ]
    policy = policy_for(*host_rules(command))
    original_consume = policy.consume_receipt
    authorized_resources: list[str] = []
    launch: dict[str, Any] = {}
    real_popen = subprocess.Popen

    def change_path_then_consume(
        receipt: ExecutionAdmissionReceipt,
        identity_arg: SecurityIdentity | None,
        action: ProposedAction,
    ) -> None:
        assert action.resource is not None
        authorized_resources.append(action.resource)
        monkeypatch.setenv("PATH", "changed-after-normalization")
        return original_consume(receipt, identity_arg, action)

    def tracking_popen(
        *args: Any, **kwargs: Any
    ) -> subprocess.Popen[bytes]:
        launch["executable"] = kwargs.get("executable")
        launch["environment"] = kwargs.get("env")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(policy, "consume_receipt", change_path_then_consume)
    monkeypatch.setattr("sentinel.execution.command.subprocess.Popen", tracking_popen)
    result = CommandExecutor(action_policy=policy).run(command, identity=identity)
    child_executable, child_path = result.stdout.splitlines()
    assert Path(child_executable).resolve() == Path(sys.executable).resolve()
    assert authorized_resources == [str(Path(sys.executable).resolve())]
    assert launch["executable"] == authorized_resources[0]
    assert launch["environment"]["PATH"] == captured_path
    assert child_path == captured_path


def test_admitted_audit_failure_prevents_launch_and_burns_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "--version"]

    class FailAdmittedRecorder:
        def __init__(self) -> None:
            self.events: list[ActionAuditEvent] = []

        def record(self, event: ActionAuditEvent) -> None:
            if event.phase == "admission_authorized":
                raise OSError("admission audit unavailable")
            self.events.append(event)

    recorder = FailAdmittedRecorder()
    security = SecurityManager()
    security.grant(Role.USER, Permission.EXECUTE)
    registered = SecurityIdentity("audit-failure", "Audit Failure", {Role.USER})
    security.register_identity(
        registered, SecurityCredentials("audit-failure", "test-only")
    )
    policy = ActionPolicy(
        security, (host_rules(command)[0],), audit_recorder=recorder
    )
    original_consume = policy.consume_receipt
    consumed: list[tuple[ExecutionAdmissionReceipt, ProposedAction]] = []
    launch_calls: list[bool] = []

    def capture_receipt(
        receipt: ExecutionAdmissionReceipt,
        identity_arg: SecurityIdentity | None,
        action: ProposedAction,
    ) -> None:
        consumed.append((receipt, action))
        original_consume(receipt, identity_arg, action)

    def unexpected_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        launch_calls.append(True)
        raise AssertionError("Popen must not follow failed admission audit.")

    monkeypatch.setattr(policy, "consume_receipt", capture_receipt)
    monkeypatch.setattr(
        "sentinel.execution.command.subprocess.Popen", unexpected_popen
    )
    with pytest.raises(PermissionError, match="audit recording failed"):
        CommandExecutor(action_policy=policy).run(command, identity=registered)

    assert launch_calls == []
    assert len(consumed) == 1
    receipt, action = consumed[0]
    with pytest.raises(PermissionError, match="invalid"):
        original_consume(receipt, registered, action)


def test_launch_failure_burns_consumed_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "--version"]
    policy, registered = _isolated_policy(command)
    original_consume = policy.consume_receipt
    consumed: list[tuple[ExecutionAdmissionReceipt, ProposedAction]] = []

    def capture_receipt(
        receipt: ExecutionAdmissionReceipt,
        identity_arg: SecurityIdentity | None,
        action: ProposedAction,
    ) -> None:
        consumed.append((receipt, action))
        original_consume(receipt, identity_arg, action)

    def fail_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        raise OSError("controlled launch failure")

    monkeypatch.setattr(policy, "consume_receipt", capture_receipt)
    monkeypatch.setattr("sentinel.execution.command.subprocess.Popen", fail_popen)
    with pytest.raises(CommandError, match="could not be started"):
        CommandExecutor(action_policy=policy).run(command, identity=registered)

    receipt, action = consumed[0]
    with pytest.raises(PermissionError, match="invalid"):
        original_consume(receipt, registered, action)


def test_permission_revocation_before_receipt_consumption_denies_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "--version"]
    policy, registered = _isolated_policy(command)
    executor = CommandExecutor(action_policy=policy)
    waiting_to_consume = Event()
    resume_consumption = Event()
    errors: list[BaseException] = []
    original_consume = policy.consume_receipt

    def pause_before_consume(
        receipt: ExecutionAdmissionReceipt,
        identity_arg: SecurityIdentity | None,
        action: ProposedAction,
    ) -> None:
        waiting_to_consume.set()
        if not resume_consumption.wait(timeout=5):
            raise TimeoutError("test did not resume receipt consumption")
        original_consume(receipt, identity_arg, action)

    def unexpected_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        raise AssertionError("Revoked permission must prevent launch.")

    def run_command() -> None:
        try:
            executor.run(command, identity=registered)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(policy, "consume_receipt", pause_before_consume)
    monkeypatch.setattr(
        "sentinel.execution.command.subprocess.Popen", unexpected_popen
    )
    worker = Thread(target=run_command)
    worker.start()
    try:
        assert waiting_to_consume.wait(timeout=5)
        policy.security.revoke(Role.USER, Permission.EXECUTE)
    finally:
        resume_consumption.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], PermissionError)


def test_permission_revocation_after_consumption_does_not_cancel_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "-c", "print('admitted')"]
    policy, registered = _isolated_policy(command)
    executor = CommandExecutor(action_policy=policy)
    consumed = Event()
    resume_launch = Event()
    errors: list[BaseException] = []
    results: list[str] = []
    original_consume = policy.consume_receipt

    def pause_after_consume(
        receipt: ExecutionAdmissionReceipt,
        identity_arg: SecurityIdentity | None,
        action: ProposedAction,
    ) -> None:
        original_consume(receipt, identity_arg, action)
        consumed.set()
        if not resume_launch.wait(timeout=5):
            raise TimeoutError("test did not resume process creation")

    def run_command() -> None:
        try:
            results.append(executor.run(command, identity=registered).stdout.strip())
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(policy, "consume_receipt", pause_after_consume)
    worker = Thread(target=run_command)
    worker.start()
    try:
        assert consumed.wait(timeout=5)
        policy.security.revoke(Role.USER, Permission.EXECUTE)
    finally:
        resume_launch.set()
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert errors == []
    assert results == ["admitted"]



def test_command_output_is_bounded() -> None:
    command = [sys.executable, "-c", "print('x' * 1000)"]
    executor = CommandExecutor(
        action_policy=policy_for(*host_rules(command)),
        max_output_bytes=32,
    )

    result = executor.run(command, identity=identity)

    assert result.stdout.endswith("[Sentinel: output truncated]")
    assert len(result.stdout.splitlines()[0].encode("utf-8")) <= 32


def test_timeout_terminates_and_reaps_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "-c", "import time; time.sleep(30)"]
    executor = CommandExecutor(
        action_policy=policy_for(*host_rules(command)),
        timeout=0.1,
    )
    started: list[subprocess.Popen[bytes]] = []
    original_popen = subprocess.Popen

    def tracking_popen(
        *args: Any,
        **kwargs: Any,
    ) -> subprocess.Popen[bytes]:
        process = original_popen(*args, **kwargs)
        started.append(process)
        return process

    monkeypatch.setattr("sentinel.execution.command.subprocess.Popen", tracking_popen)
    with pytest.raises(ExecutionTimeoutError):
        executor.run(command, identity=identity)

    assert len(started) == 1
    assert started[0].poll() is not None


def test_command_does_not_inherit_unallowlisted_secrets(monkeypatch) -> None:
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "must-not-leak")
    command = [
        sys.executable,
        "-c",
        "import os; print(os.environ.get('SENTINEL_ADMIN_SECRET', 'absent'))",
    ]
    executor = CommandExecutor(action_policy=policy_for(*host_rules(command)))

    result = executor.run(command, identity=identity)

    assert result.succeeded
    assert result.stdout.strip() == "absent"


def test_command_receives_only_explicit_additional_environment(monkeypatch) -> None:
    monkeypatch.setenv("SENTINEL_CHILD_SETTING", "allowed-value")
    monkeypatch.setenv("SENTINEL_ADMIN_SECRET", "must-not-leak")
    command = [
        sys.executable,
        "-c",
        "import os; print(os.environ.get('SENTINEL_CHILD_SETTING')); "
        "print('PATH' in os.environ); "
        "print(os.environ.get('SENTINEL_ADMIN_SECRET', 'absent'))",
    ]
    executor = CommandExecutor(
        action_policy=policy_for(*host_rules(command)),
        environment_allowlist={"SENTINEL_CHILD_SETTING"},
    )

    result = executor.run(command, identity=identity)

    assert result.succeeded
    lines = result.stdout.splitlines()
    assert lines[0] == "allowed-value"
    assert lines[1] == "True"
    assert lines[2] == "absent"


@pytest.mark.skipif(
    sys.platform != "linux", reason="Linux process-group integration test"
)
def test_command_parent_exit_terminates_descendant_holding_output_pipes(
    tmp_path: Path,
) -> None:
    import time

    pid_file = tmp_path / "inherited-pipe-child.pid"
    command = [
        sys.executable,
        "-c",
        "import pathlib,subprocess,sys; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))",
    ]
    executor = CommandExecutor(
        action_policy=policy_for(*host_rules(command)),
        timeout=5.0,
    )

    result = executor.run(command, identity=identity)

    assert result.succeeded
    child_pid = int(pid_file.read_text(encoding="ascii"))

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break

        stat_path = f"/proc/{child_pid}/stat"
        if os.path.exists(stat_path):
            with open(stat_path, encoding="ascii") as stat_file:
                state = stat_file.read().split()[2]
            if state == "Z":
                break
        time.sleep(0.05)
    else:
        pytest.fail(
            "Command returned while a descendant still held inherited output pipes."
        )


@pytest.mark.skipif(
    sys.platform != "linux", reason="Linux process-group integration test"
)
def test_command_timeout_kills_descendants(tmp_path: Path) -> None:
    import time

    pid_file = tmp_path / "timeout-child.pid"
    command = [
        sys.executable,
        "-c",
        "import pathlib,subprocess,sys,time; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid)); "
        "time.sleep(60)",
    ]
    executor = CommandExecutor(
        action_policy=policy_for(*host_rules(command)),
        timeout=2.0,
    )

    with pytest.raises(ExecutionTimeoutError):
        executor.run(command, identity=identity)

    child_pid = int(pid_file.read_text(encoding="ascii"))
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        stat_path = f"/proc/{child_pid}/stat"
        if os.path.exists(stat_path):
            with open(stat_path, encoding="ascii") as stat_file:
                state = stat_file.read().split()[2]
            if state == "Z":
                break
        time.sleep(0.05)
    else:
        pytest.fail("Timed-out command left a descendant process alive.")

@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Linux process-group integration test",
)
def test_process_group_cleanup_kills_descendant_after_leader_exits(
    tmp_path,
):
    import os
    import signal
    import subprocess
    import sys
    import time

    from sentinel.execution.command import _terminate_process_tree

    pid_file = tmp_path / "orphaned-descendant.pid"
    command = [
        sys.executable,
        "-c",
        "import pathlib,subprocess,sys; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))",
    ]

    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    try:
        assert process.wait(timeout=5) == 0
        child_pid = int(pid_file.read_text(encoding="ascii"))

        # The leader has exited, but its child still belongs to its process group.
        _terminate_process_tree(process)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break

            stat_path = Path(f"/proc/{child_pid}/stat")
            if stat_path.exists():
                fields = stat_path.read_text(encoding="ascii").split()
                if len(fields) > 2 and fields[2] == "Z":
                    break
            time.sleep(0.05)
        else:
            pytest.fail("Descendant survived process-group cleanup.")
    finally:
        # Test cleanup only; the production helper is what the assertion tests.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()

def test_reader_thread_start_failure_records_terminal_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "-c", "print('must-not-escape')"]
    recorder = InMemoryActionAuditRecorder()
    policy = policy_for(*host_rules(command), audit_recorder=recorder)

    def fail_reader_start(self: Thread) -> None:
        raise RuntimeError("controlled reader startup failure")

    monkeypatch.setattr(Thread, "start", fail_reader_start)
    with pytest.raises(RuntimeError, match="reader startup failure"):
        CommandExecutor(action_policy=policy).run(command, identity=identity)

    outcomes = [event for event in recorder.events if event.phase == "failed"]
    assert len(outcomes) == 1
    assert outcomes[0].detail == "execution_failed"

def test_output_reader_failure_records_failed_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = [sys.executable, "-c", "print('partial')"]
    recorder = InMemoryActionAuditRecorder()
    policy = policy_for(*host_rules(command), audit_recorder=recorder)
    monkeypatch.setattr(
        "sentinel.execution.command.threading.Thread",
        Thread,
    )
    original_popen = subprocess.Popen

    class FailingStream:
        def __init__(self, stream: Any) -> None:
            self._stream = stream

        def read(self, _size: int = -1) -> bytes:
            raise OSError("controlled output read failure")

        def close(self) -> None:
            self._stream.close()

    class WrappedProcess:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._process = original_popen(*args, **kwargs)
            self.stdout = FailingStream(self._process.stdout)
            self.stderr = FailingStream(self._process.stderr)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._process, name)

    monkeypatch.setattr(
        "sentinel.execution.command.subprocess.Popen",
        WrappedProcess,
    )
    with pytest.raises(CommandError, match="output reader failed"):
        CommandExecutor(action_policy=policy).run(command, identity=identity)

    failures = [event for event in recorder.events if event.phase == "failed"]
    assert len(failures) == 1
    assert failures[0].detail == "execution_failed"
