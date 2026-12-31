"""
Command execution utilities for the Execution subsystem.
"""

from __future__ import annotations

import math
import os
import signal
import subprocess
import threading
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sentinel.execution.constants import (
    DEFAULT_SHELL,
    DEFAULT_TIMEOUT_SECONDS,
)
from sentinel.execution.exceptions import (
    CommandError,
    ExecutionTimeoutError,
)
from sentinel.execution.invocation import normalize_invocation
from sentinel.security.action_policy import (
    ActionApproval,
    ActionPolicy,
    ActionPolicyError,
    ActionType,
)
from sentinel.security.identity import SecurityIdentity


def _terminate_process_tree(process: subprocess.Popen[bytes]) -> None:
    """Terminate a POSIX process group, including surviving descendants."""
    if os.name == "posix":
        killpg = getattr(os, "killpg", None)
        sigkill = getattr(signal, "SIGKILL", None)
        if not callable(killpg) or not isinstance(sigkill, int):
            raise RuntimeError(
                "POSIX process-group termination is unavailable."
            )
        try:
            killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        # The leader may exit while descendants retain the process group.
        try:
            killpg(process.pid, sigkill)
        except ProcessLookupError:
            pass
        if process.poll() is None:
            process.wait()
        return
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

@dataclass(slots=True, frozen=True)
class CommandResult:
    """
    Represents the result of a command execution.
    """

    command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0


class CommandExecutor:
    """
    Executes operating system commands safely.
    """

    def __init__(
        self,
        *,
        shell: bool = DEFAULT_SHELL,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        cwd: str | Path | None = None,
        action_policy: ActionPolicy | None = None,
        max_output_bytes: int = 1_048_576,
        environment_allowlist: Collection[str] | None = None,
    ) -> None:
        if shell:
            raise ValueError("shell=True is not supported; pass an argument sequence")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be a finite number greater than zero.")
        if (
            isinstance(max_output_bytes, bool)
            or not isinstance(max_output_bytes, int)
            or max_output_bytes <= 0
        ):
            raise ValueError("max_output_bytes must be a positive integer.")
        self._shell = False
        self._timeout = timeout
        self._cwd = Path(cwd).resolve() if cwd else None
        self._action_policy = action_policy
        self._max_output_bytes = max_output_bytes
        if environment_allowlist is not None and (
            isinstance(environment_allowlist, (str, bytes))
            or any(not isinstance(name, str) for name in environment_allowlist)
        ):
            raise TypeError("environment_allowlist must be a collection of names.")
        self._environment_allowlist = (
            None if environment_allowlist is None else frozenset(environment_allowlist)
        )

    @property
    def action_policy(self) -> ActionPolicy | None:
        return self._action_policy

    def run(
        self,
        command: Sequence[str],
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> CommandResult:
        """
        Execute a command and return its result.
        """
        invocation = normalize_invocation(
            command,
            action_type=ActionType.COMMAND,
            identity=identity,
            cwd=self._cwd,
            options={
                "max_output_bytes": self._max_output_bytes,
                "shell": False,
                "stderr": "pipe",
                "stdin": "inherit",
                "stdout": "pipe",
                "timeout": self._timeout,
            },
            environment_allowlist=self._environment_allowlist,
        )
        timeout = invocation.timeout_seconds
        max_output_bytes = invocation.max_output_bytes
        policy = self._action_policy
        if policy is None:
            raise PermissionError("Command execution requires an action policy.")
        action = invocation.action
        receipt = policy.authorize_and_issue_receipt(
            identity, action, approval=approval
        )

        process: subprocess.Popen[bytes] | None = None
        captured: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
        truncated = {"stdout": False, "stderr": False}
        readers: list[threading.Thread] = []
        reader_errors: list[BaseException] = []
        execution_started = False
        outcome_recorded = False
        terminal_outcome: tuple[bool, str] | None = None
        try:
            try:
                policy.consume_receipt(
                    receipt,
                    identity,
                    action,
                )
                if identity is None:
                    raise ActionPolicyError("An authenticated identity is required.")
                policy.record_execution_started(
                    identity,
                    action,
                    approval=approval,
                )
                execution_started = True
                process = subprocess.Popen(
                    list(invocation.argv),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=invocation.cwd,
                    env=invocation.environment_dict(),
                    executable=invocation.executable_path,
                    shell=False,
                    start_new_session=(os.name == "posix"),
                )
            except ActionPolicyError:
                raise
            for name, stream in (
                ("stdout", process.stdout),
                ("stderr", process.stderr),
            ):
                if stream is None:
                    continue

                def drain(
                    key: str = name,
                    source: Any = stream,
                ) -> None:
                    try:
                        while True:
                            chunk = source.read(8192)
                            if not chunk:
                                break
                            remaining = max_output_bytes - len(captured[key])
                            if remaining > 0:
                                captured[key].extend(chunk[:remaining])
                            if len(chunk) > remaining:
                                truncated[key] = True
                    except BaseException as exc:
                        reader_errors.append(exc)

                reader = threading.Thread(target=drain, daemon=True)
                readers.append(reader)
                reader.start()
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(process)
                for reader in readers:
                    reader.join(timeout=2.0)
                terminal_outcome = (False, "timeout")
                policy.record_outcome(
                    identity,
                    action,
                    succeeded=False,
                    detail="timeout",
                    approval=approval,
                )
                outcome_recorded = True
                raise ExecutionTimeoutError(
                    f"Command timed out after {timeout} seconds."
                ) from None
            for reader in readers:
                reader.join(timeout=2.0)
            if reader_errors:
                raise CommandError(
                    "Command output reader failed; output is incomplete."
                ) from reader_errors[0]
            if any(reader.is_alive() for reader in readers):
                if os.name == "posix":
                    _terminate_process_tree(process)
                else:
                    process.kill()
                    process.wait()

                for reader in readers:
                    reader.join(timeout=2.0)

                if any(reader.is_alive() for reader in readers):
                    raise CommandError(
                        "Command output could not be collected safely."
                    )
            stdout = bytes(captured["stdout"]).decode("utf-8", errors="replace")
            stderr = bytes(captured["stderr"]).decode("utf-8", errors="replace")
            if truncated["stdout"]:
                stdout += "\n[Sentinel: output truncated]"
            if truncated["stderr"]:
                stderr += "\n[Sentinel: output truncated]"
            terminal_outcome = (returncode == 0, f"exit_code:{returncode}")
            policy.record_outcome(
                identity,
                action,
                succeeded=(returncode == 0),
                detail=f"exit_code:{returncode}",
                approval=approval,
            )
            outcome_recorded = True
        except subprocess.TimeoutExpired:
            raise ExecutionTimeoutError(
                f"Command timed out after {timeout} seconds."
            ) from None
        except ActionPolicyError as primary_exc:
            if execution_started and not outcome_recorded:
                try:
                    succeeded, detail = terminal_outcome or (
                        False,
                        "execution_failed",
                    )
                    policy.record_outcome(
                        identity,
                        action,
                        succeeded=succeeded,
                        detail=detail,
                        approval=approval,
                    )
                    outcome_recorded = True
                except BaseException as audit_exc:
                    if hasattr(primary_exc, "add_note"):
                        primary_exc.add_note(
                            f"Command failure audit retry also failed: "
                            f"{audit_exc!r}"
                        )
            raise
        except PermissionError:
            raise
        except OSError as exc:
            cleanup_error: BaseException | None = None
            if process is not None:
                try:
                    _terminate_process_tree(process)
                except BaseException as cleanup_exc:
                    cleanup_error = cleanup_exc
            if execution_started and not outcome_recorded:
                try:
                    policy.record_outcome(
                        identity,
                        action,
                        succeeded=False,
                        detail=(
                            "execution_failed"
                            if process is not None
                            else "launch_error"
                        ),
                        approval=approval,
                    )
                    outcome_recorded = True
                except BaseException as audit_exc:
                    if cleanup_error is None:
                        cleanup_error = audit_exc
            command_error = CommandError("Command could not be started.")
            if cleanup_error is not None and hasattr(command_error, "add_note"):
                command_error.add_note(
                    f"Command cleanup or failure audit also failed: "
                    f"{cleanup_error!r}"
                )
            raise command_error from exc
        except BaseException as primary_exc:
            failure_failure_cleanup_error: BaseException | None = None
            if process is not None:
                try:
                    _terminate_process_tree(process)
                except BaseException as exc:
                    failure_failure_cleanup_error = exc
            for reader in readers:
                try:
                    reader.join(timeout=2.0)
                except BaseException as exc:
                    if failure_failure_cleanup_error is None:
                        failure_failure_cleanup_error = exc
            if execution_started and not outcome_recorded:
                try:
                    succeeded, detail = terminal_outcome or (
                        False,
                        "execution_failed",
                    )
                    policy.record_outcome(
                        identity,
                        action,
                        succeeded=succeeded,
                        detail=detail,
                        approval=approval,
                    )
                    outcome_recorded = True
                except BaseException as exc:
                    if failure_failure_cleanup_error is None:
                        failure_failure_cleanup_error = exc
            if failure_failure_cleanup_error is not None:
                # Preserve the primary execution failure while retaining cleanup
                # and audit diagnostics for callers.
                if hasattr(primary_exc, "add_note"):
                    primary_exc.add_note(
                        f"Command cleanup or failure audit also failed: "
                        f"{failure_failure_cleanup_error!r}"
                    )
            raise
        finally:
            if process is not None:
                for stream in (process.stdout, process.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()

        return CommandResult(
            # Do not retain arbitrary arguments, which may contain secrets.
            command=(Path(invocation.executable_path).name,),
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )

    def run_checked(
        self,
        command: Sequence[str],
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> CommandResult:
        """
        Execute a command and raise an exception if it fails.
        """
        result = self.run(command, identity=identity, approval=approval)

        if not result.succeeded:
            raise CommandError(f"Command failed with exit code {result.returncode}.")

        return result
