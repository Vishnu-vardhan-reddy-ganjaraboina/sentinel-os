"""
Process management for the Execution subsystem.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections.abc import Collection, Sequence
from pathlib import Path
from threading import Condition, RLock
from typing import Any

from sentinel.execution.constants import (
    DEFAULT_SHELL,
    DEFAULT_TERMINATE_TIMEOUT,
    TEXT_MODE,
)
from sentinel.execution.exceptions import ProcessError
from sentinel.execution.invocation import normalize_invocation
from sentinel.execution.windows_job import WindowsProcessTreeJob
from sentinel.security.action_policy import (
    ActionApproval,
    ActionPolicy,
    ActionPolicyError,
    ActionType,
    ProposedAction,
)
from sentinel.security.identity import SecurityIdentity


class ProcessManager:
    """Manages long-running operating system processes."""

    def __init__(
        self,
        *,
        shell: bool = DEFAULT_SHELL,
        cwd: str | Path | None = None,
        action_policy: ActionPolicy | None = None,
        max_output_bytes: int = 1_048_576,
        environment_allowlist: Collection[str] | None = None,
    ) -> None:
        if shell:
            raise ValueError("shell=True is not supported; pass an argument sequence")
        if (
            isinstance(max_output_bytes, bool)
            or not isinstance(max_output_bytes, int)
            or max_output_bytes <= 0
        ):
            raise ValueError("max_output_bytes must be a positive integer.")

        self._shell = False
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
        self._process: subprocess.Popen[str] | None = None
        self._windows_job: WindowsProcessTreeJob | None = None
        self._lock = RLock()
        self._outcome_condition = Condition(self._lock)
        self._termination_lock = threading.Lock()
        self._shutdown = False
        self._stdout = bytearray()
        self._stderr = bytearray()
        self._output_truncated = False
        self._readers: list[threading.Thread] = []
        self._action: ProposedAction | None = None
        self._identity: SecurityIdentity | None = None
        self._approval: ActionApproval | None = None
        self._outcome_recorded = False
        self._outcome_recording = False

    @property
    def action_policy(self) -> ActionPolicy | None:
        return self._action_policy

    @property
    def owner_id(self) -> str | None:
        with self._lock:
            return self._identity.id if self._identity is not None else None

    @property
    def pid(self) -> int | None:
        with self._lock:
            return None if self._process is None else self._process.pid

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._process is not None and self._process.poll() is None

    def start(
        self,
        command: Sequence[str],
        *,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
    ) -> int:
        """Start a new process."""
        with self._lock:
            if self._shutdown:
                raise ProcessError("Process manager has been shut down.")
        try:
            invocation = normalize_invocation(
                command,
                action_type=ActionType.PROCESS,
                identity=identity,
                cwd=self._cwd,
                options={
                    "max_output_bytes": self._max_output_bytes,
                    "shell": False,
                    "stderr": "pipe",
                    "stdin": "pipe",
                    "stdout": "pipe",
                    "text": TEXT_MODE,
                },
                environment_allowlist=self._environment_allowlist,
            )
        except (TypeError, ValueError) as exc:
            raise ProcessError("Command must be a valid native invocation.") from exc
        max_output_bytes = invocation.max_output_bytes
        policy = self._action_policy
        if policy is None:
            raise PermissionError("Process execution requires an action policy.")
        action = invocation.action
        with self._lock:
            if self._shutdown:
                raise ProcessError("Process manager has been shut down.")

            if self._process is not None:
                if self._process.poll() is None:
                    raise ProcessError("A process is already running.")
                self._close_streams(self._process)
                self._process = None
                if self._windows_job is not None:
                    self._windows_job.close()
                    self._windows_job = None

            try:
                receipt = policy.authorize_and_issue_receipt(
                    identity, action, approval=approval
                )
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
                process = subprocess.Popen(
                    list(invocation.argv),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.PIPE,
                    text=TEXT_MODE,
                    cwd=invocation.cwd,
                    env=invocation.environment_dict(),
                    executable=invocation.executable_path,
                    shell=False,
                    start_new_session=(os.name == "posix"),
                    creationflags=(0x00000004 if os.name == "nt" else 0),
                )
            except ActionPolicyError:
                raise
            except OSError as exc:
                policy.record_outcome(
                    identity,
                    action,
                    succeeded=False,
                    detail="launch_error",
                    approval=approval,
                )
                raise ProcessError("Process could not be started.") from exc

            if os.name == "nt":
                try:
                    self._windows_job = WindowsProcessTreeJob(process.pid)
                except BaseException as exc:
                    try:
                        if process.poll() is None:
                            process.kill()
                        process.wait()
                    finally:
                        self._close_streams(process)
                    policy.record_outcome(
                        identity,
                        action,
                        succeeded=False,
                        detail="containment_setup_error",
                        approval=approval,
                    )
                    raise ProcessError(
                        "Windows process containment could not be established."
                    ) from exc

            self._process = process
            self._stdout = bytearray()
            self._stderr = bytearray()
            self._output_truncated = False
            self._identity = identity
            self._approval = approval
            self._action = action
            self._outcome_recorded = False
            self._outcome_recording = False
            self._readers = [
                threading.Thread(
                    target=self._drain,
                    args=(process.stdout, self._stdout, max_output_bytes),
                    daemon=True,
                ),
                threading.Thread(
                    target=self._drain,
                    args=(process.stderr, self._stderr, max_output_bytes),
                    daemon=True,
                ),
            ]
            try:
                for reader in self._readers:
                    reader.start()
            except BaseException as exc:
                # A partially started reader set must not leave the child or
                # its descendants alive, and the admitted execution must have
                # a terminal audit outcome. Preserve the startup exception if
                # any best-effort cleanup or audit operation also fails.
                cleanup_errors: list[BaseException] = []
                job = self._windows_job
                if job is not None:
                    try:
                        job.terminate()
                    except BaseException as cleanup_exc:
                        cleanup_errors.append(cleanup_exc)
                else:
                    try:
                        self._terminate_process_tree(process)
                    except BaseException as cleanup_exc:
                        cleanup_errors.append(cleanup_exc)
                if cleanup_errors and process.poll() is None:
                    try:
                        process.kill()
                    except BaseException as cleanup_exc:
                        cleanup_errors.append(cleanup_exc)
                try:
                    process.wait()
                except BaseException as cleanup_exc:
                    cleanup_errors.append(cleanup_exc)
                try:
                    self._close_streams(process)
                except BaseException as cleanup_exc:
                    cleanup_errors.append(cleanup_exc)
                for reader in self._readers:
                    try:
                        if reader.is_alive():
                            reader.join(timeout=2.0)
                    except BaseException as cleanup_exc:
                        cleanup_errors.append(cleanup_exc)
                try:
                    self._record_outcome(
                        succeeded=False,
                        detail="execution_failed",
                    )
                except BaseException as cleanup_exc:
                    cleanup_errors.append(cleanup_exc)
                finally:
                    self._process = None
                    self._windows_job = None
                    if job is not None:
                        try:
                            job.close()
                        except BaseException as cleanup_exc:
                            cleanup_errors.append(cleanup_exc)
                    self._identity = None
                    self._approval = None
                    self._action = None
                for cleanup_error in cleanup_errors:
                    exc.add_note(
                        "Process startup cleanup failed: "
                        f"{type(cleanup_error).__name__}: {cleanup_error}"
                    )
                raise
            return process.pid

    def wait(
        self,
        timeout: float | None = None,
        *,
        identity: SecurityIdentity | None = None,
    ) -> int:
        """Wait for the process to finish and return its exit code."""
        with self._lock:
            process = self._process
            if process is None:
                raise ProcessError("No process has been started.")
            self._require_owner(identity)

        # Do not hold the manager lock while waiting: terminate() must
        # be able to signal a process another thread is waiting for.
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise
        for reader in self._readers:
            reader.join(timeout=2.0)
        self._record_outcome(
            succeeded=(returncode == 0),
            detail=f"exit_code:{returncode}",
        )
        return returncode

    def terminate(self, *, identity: SecurityIdentity | None = None) -> None:
        """Terminate the process, escalating to kill if necessary."""
        self._terminate(identity=identity, internal=False)

    def _terminate(
        self,
        *,
        identity: SecurityIdentity | None,
        internal: bool,
    ) -> None:
        with self._lock:
            process = self._process
            if not internal:
                self._require_owner(identity)

        if process is None:
            return

        # Serialize process-tree teardown. Concurrent callers may otherwise
        # signal a process group after the first caller has already removed it.
        with self._termination_lock:
            with self._lock:
                if self._process is not process:
                    return
            try:
                if os.name == "nt" and self._windows_job is not None:
                    self._windows_job.terminate()
                    process.wait()
                else:
                    self._terminate_process_tree(process)
            finally:
                # A handle-close failure must not skip manager-state cleanup or
                # outcome recording. Detach the job first so later cleanup
                # cannot accidentally reuse a partially closed handle.
                job = self._windows_job
                self._windows_job = None
                try:
                    if job is not None:
                        job.close()
                finally:
                    with self._lock:
                        if self._process is process:
                            self._close_streams(process)
                            self._process = None
                    for reader in self._readers:
                        reader.join(timeout=2.0)
                    self._record_outcome(succeeded=False, detail="terminated")

    def read_output(
        self,
        *,
        identity: SecurityIdentity | None = None,
    ) -> tuple[str, str]:
        """Collect stdout and stderr from the process."""
        with self._lock:
            process = self._process
            self._require_owner(identity)

        if process is None:
            raise ProcessError("No process has been started.")

        try:
            returncode = process.wait()
            self._record_outcome(
                succeeded=(returncode == 0),
                detail=f"exit_code:{returncode}",
            )
            for reader in self._readers:
                reader.join(timeout=2.0)
            suffix = "\n[Sentinel: output truncated]" if self._output_truncated else ""
            stdout = bytes(self._stdout).decode("utf-8", errors="replace") + suffix
            stderr = bytes(self._stderr).decode("utf-8", errors="replace") + suffix
            return stdout, stderr
        finally:
            if process.poll() is not None:
                with self._lock:
                    outcome_recorded = self._outcome_recorded
                    if self._process is process and outcome_recorded:
                        self._close_streams(process)
                        self._process = None
                        if self._windows_job is not None:
                            self._windows_job.close()
                            self._windows_job = None

    def shutdown(self) -> None:
        """Prevent future starts and clean up any managed process."""
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            process = self._process

        try:
            self._terminate(identity=None, internal=True)
        except Exception:
            if process is not None:
                try:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                except Exception:
                    pass
                finally:
                    try:
                        self._close_streams(process)
                    except Exception:
                        pass
                    with self._lock:
                        if self._process is process:
                            self._process = None
                        if self._windows_job is not None:
                            self._windows_job.close()
                            self._windows_job = None
            raise

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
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
                process.wait(timeout=DEFAULT_TERMINATE_TIMEOUT)
            except subprocess.TimeoutExpired:
                pass
            # The leader may exit while descendants retain the process group.
            try:
                killpg(process.pid, sigkill)
            except (ProcessLookupError, PermissionError):
                # A concurrent terminator may have already reaped the group.
                # Do not suppress permission errors while the leader is alive.
                if process.poll() is None:
                    raise
            if process.poll() is None:
                process.wait()
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=DEFAULT_TERMINATE_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    @staticmethod
    def _close_streams(process: subprocess.Popen[str]) -> None:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def _drain(
        self,
        stream: Any,
        output: bytearray,
        max_output_bytes: int,
    ) -> None:
        if stream is None:
            return
        while True:
            try:
                chunk = stream.read(8192)
            except (OSError, ValueError):
                return
            if not chunk:
                return
            encoded = chunk.encode("utf-8", errors="replace")
            with self._lock:
                remaining = max_output_bytes - len(output)
                if remaining > 0:
                    output.extend(encoded[:remaining])
                if len(encoded) > remaining:
                    self._output_truncated = True

    def _require_owner(self, identity: SecurityIdentity | None) -> None:
        if identity is None or self._identity is not identity:
            raise PermissionError("Identity does not own the managed process.")

    def _record_outcome(self, *, succeeded: bool, detail: str) -> None:
        with self._outcome_condition:
            while self._outcome_recording:
                self._outcome_condition.wait()
            if (
                self._outcome_recorded
                or self._action_policy is None
                or self._action is None
            ):
                return
            self._outcome_recording = True
            identity = self._identity
            action = self._action
            approval = self._approval
        try:
            self._action_policy.record_outcome(
                identity,
                action,
                succeeded=succeeded,
                detail=detail,
                approval=approval,
            )
        except BaseException:
            with self._outcome_condition:
                self._outcome_recording = False
                self._outcome_condition.notify_all()
            raise
        with self._outcome_condition:
            self._outcome_recorded = True
            self._outcome_recording = False
            self._approval = None
            self._outcome_condition.notify_all()
