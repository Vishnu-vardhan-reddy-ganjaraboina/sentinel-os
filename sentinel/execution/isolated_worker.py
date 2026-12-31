"""Parent-side supervisor for isolated callable workers."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event, Thread
from typing import Any, cast

from sentinel.execution.exceptions import (
    ExecutionTimeoutError,
    ProcessError,
    TaskCancelledError,
)
from sentinel.plugins.dispatch import PluginDispatchConsumer, PluginHookPermit
from sentinel.security.action_policy import (
    ActionApproval,
    ActionOrigin,
    ActionPolicy,
    ActionPolicyError,
    ActionType,
    ProposedAction,
)
from sentinel.security.identity import SecurityIdentity


def _mark_workspace_retention(error: BaseException) -> None:
    """Mark an error when worker termination cannot be confirmed."""
    setattr(error, "_sentinel_retain_workspace", True)  # noqa: B010


def _snapshot_ignore(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    ignored_directories = {
        "__pycache__", ".git", ".pytest_cache", ".mypy_cache",
        ".ruff_cache", ".tox", "node_modules",
    }
    ignored_suffixes = {
        ".pyc", ".pyo", ".bak", ".orig", ".old", ".tmp", ".swp",
    }

    for name in names:
        candidate = Path(directory) / name
        lowered = name.lower()
        if candidate.is_dir() and not candidate.is_symlink():
            if name in ignored_directories or "backup" in lowered:
                ignored.add(name)
        elif (
            "backup" in lowered
            or name.endswith("~")
            or candidate.suffix.lower() in ignored_suffixes
        ):
            ignored.add(name)

    return ignored


def _create_package_snapshot(
    destination: Path,
    *,
    source: Path | None = None,
) -> Path:
    """Copy a clean Sentinel package tree for read-only worker mounting."""
    package_source = (
        Path(__file__).resolve().parents[1] if source is None else source
    )

    if package_source.is_symlink():
        raise ProcessError("Sentinel package source must not be a symlink.")

    try:
        package_source = package_source.resolve(strict=True)
    except OSError as exc:
        raise ProcessError("Sentinel package source is unavailable.") from exc

    if not package_source.is_dir():
        raise ProcessError("Sentinel package source must be a directory.")

    required = (
        package_source / "__init__.py",
        package_source / "execution" / "worker.py",
        package_source / "configs" / "development.yaml",
    )
    if not all(path.is_file() for path in required):
        raise ProcessError("Sentinel package source is incomplete.")

    # Do not follow or copy symlinks from the live package tree.
    for current, directories, files in os.walk(
        package_source, followlinks=False
    ):
        current_path = Path(current)
        for name in (*directories, *files):
            candidate = current_path / name
            if candidate.is_symlink():
                raise ProcessError(
                    f"Sentinel package source contains a symlink: {candidate}"
                )

    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ProcessError("Sentinel package snapshot destination already exists.")

    try:
        shutil.copytree(
            package_source,
            destination,
            ignore=_snapshot_ignore,
            symlinks=False,
        )
    except OSError as exc:
        raise ProcessError("Could not create Sentinel package snapshot.") from exc

    copied_required = (
        destination / "__init__.py",
        destination / "execution" / "worker.py",
        destination / "configs" / "development.yaml",
    )
    if not all(path.is_file() for path in copied_required):
        shutil.rmtree(destination, ignore_errors=True)
        raise ProcessError("Sentinel package snapshot is incomplete.")

    return destination.resolve(strict=True)


def _bubblewrap_profile(
    bubblewrap: Path,
    *,
    executable: Path,
    cwd: Path,
    package_source: Path | None = None,
) -> list[str]:
    """Build a minimal Linux filesystem view for an isolated worker.

    The host root is deliberately never bind-mounted. Only the system runtime,
    its Python prefixes, selected non-secret runtime metadata, and the
    dedicated writable worker directory are visible.
    """
    if sys.platform != "linux":
        raise ProcessError("Bubblewrap filesystem isolation requires Linux.")

    # Resolve aliases before rejecting dangerous writable bind destinations.
    cwd = cwd.resolve()
    if cwd in {Path("/"), Path("/tmp")}:  # nosec B108 -- reject unsafe writable roots
        raise ProcessError(
            "Bubblewrap worker cwd must not be the filesystem root or /tmp."
        )

    mounts: list[tuple[Path, Path, bool]] = []
    system_roots = (Path("/usr"),)
    for root in system_roots:
        if root.is_dir():
            mounts.append((root, root, True))

    for alias in ("/bin", "/sbin", "/lib", "/lib64"):
        path = Path(alias)
        if path.is_symlink():
            continue
        if path.is_dir():
            mounts.append((path, path, True))

    for prefix_value in {sys.prefix, sys.base_prefix}:
        prefix = Path(prefix_value).resolve()
        if prefix != Path("/") and prefix.exists() and not any(
            prefix == root or root in prefix.parents
            for root in (Path("/usr"), Path("/bin"), Path("/lib"), Path("/lib64"))
        ):
            mounts.append((prefix, prefix, True))

    for source in (
        Path("/etc/ssl/certs"),
        Path("/etc/ld.so.cache"),
        Path("/etc/ld.so.conf"),
        Path("/etc/localtime"),
        Path("/etc/passwd"),
        Path("/etc/group"),
    ):
        if source.exists():
            mounts.append((source, source, source.is_dir()))

    if package_source is not None:
        if package_source.is_symlink():
            raise ProcessError("Bubblewrap package source must not be a symlink.")
        try:
            package_source = package_source.resolve(strict=True)
        except OSError as exc:
            raise ProcessError(
                "Bubblewrap package snapshot is unavailable."
            ) from exc
        if not package_source.is_dir():
            raise ProcessError(
                "Bubblewrap package snapshot must be a directory."
            )
        if not (
            (package_source / "__init__.py").is_file()
            and (package_source / "execution" / "worker.py").is_file()
            and (package_source / "configs" / "development.yaml").is_file()
        ):
            raise ProcessError("Bubblewrap package snapshot is incomplete.")
        mounts.append((package_source, Path("/opt/sentinel"), True))

    # The worker directory is the only writable host-backed location.
    mounts.append((cwd, cwd, True))

    args = [str(bubblewrap), "--die-with-parent", "--new-session", "--unshare-net"]
    # Establish private /tmp before creating any mount destinations beneath it.
    args.extend(("--dir", "/tmp", "--tmpfs", "/tmp"))  # nosec B108 -- private sandbox tmpfs target
    destinations = {destination for _, destination, _ in mounts}
    directories: set[Path] = set()
    for destination in destinations:
        directories.update(destination.parents)
    for directory in sorted(
        (item for item in directories if item not in {Path("/"), Path("/tmp")}),  # nosec B108 -- canonical sandbox destination
        key=lambda item: (len(item.parts), str(item)),
    ):
        args.extend(("--dir", str(directory)))

    # Preserve host symlink topology without exposing unrelated root paths.
    for alias in ("/bin", "/sbin", "/lib", "/lib64"):
        path = Path(alias)
        if path.is_symlink():
            target = os.readlink(path)
            args.extend(("--symlink", target, str(path)))

    for source, destination, _is_directory in mounts:
        if destination == cwd:
            continue
        if destination in {
            Path("/bin"),
            Path("/sbin"),
            Path("/lib"),
            Path("/lib64"),
        } and destination.is_symlink():
            continue
        args.extend(("--ro-bind", str(source), str(destination)))

    args.extend(("--dev", "/dev", "--proc", "/proc"))
    if package_source is not None:
        args.extend(("--setenv", "PYTHONPATH", "/opt"))
    args.extend(("--bind", str(cwd), str(cwd), "--chdir", str(cwd)))

    visible_roots = [destination for _, destination, _ in mounts if destination != cwd]
    executable_is_visible = any(
        executable == root or root in executable.parents for root in visible_roots
    ) or executable == cwd or cwd in executable.parents
    if not executable_is_visible:
        raise ProcessError(
            "Python executable is outside the configured Bubblewrap filesystem view."
        )
    return args


@dataclass(frozen=True, slots=True)
class WorkerLimits:
    """Best-effort OS resource limits for one worker process."""

    cpu_seconds: int = 30
    memory_bytes: int = 512 * 1024 * 1024
    file_size_bytes: int = 64 * 1024 * 1024
    open_files: int = 64
    max_output_chars: int = 16_384
    max_result_bytes: int = 1_048_576
    max_request_bytes: int = 1_048_576

    def __post_init__(self) -> None:
        for name in (
            "cpu_seconds", "memory_bytes", "file_size_bytes",
            "open_files", "max_output_chars", "max_result_bytes",
            "max_request_bytes",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer.")
            if value <= 0:
                raise ValueError(f"{name} must be greater than zero.")


class IsolatedWorker:
    """Run explicitly allowlisted importable callables in disposable processes.

    This is a process boundary with OS resource controls, not a complete
    security sandbox. On POSIX, rlimits are applied in the child. On Windows,
    a Job Object is assigned before the callable request is sent to the worker.
    Filesystem and network access still require an external OS/container policy.
    """

    def __init__(
        self,
        *,
        allowed_modules: set[str],
        limits: WorkerLimits | None = None,
        cwd: str | Path | None = None,
        workspace_parent: str | Path | None = None,
        terminate_grace_seconds: float = 1.0,
        bubblewrap: bool = False,
        environment_allowlist: Collection[str] = (),
        action_policy: ActionPolicy | None = None,
    ) -> None:
        if any(
            not isinstance(name, str) or not name.strip()
            for name in allowed_modules
        ):
            raise ValueError("allowed_modules must contain valid module names.")
        if (
            isinstance(terminate_grace_seconds, bool)
            or not isinstance(terminate_grace_seconds, (int, float))
            or not math.isfinite(terminate_grace_seconds)
            or terminate_grace_seconds <= 0
        ):
            raise ValueError("terminate_grace_seconds must be positive.")
        if not isinstance(environment_allowlist, Collection) or isinstance(
            environment_allowlist, (str, bytes)
        ):
            raise TypeError("environment_allowlist must be a collection of names.")
        if any(
            not isinstance(name, str)
            or not name
            or "=" in name
            or "\x00" in name
            for name in environment_allowlist
        ):
            raise ValueError(
                "environment_allowlist must contain valid environment names."
            )
        self._allowed_modules = frozenset(allowed_modules)
        required_environment = (
            {"SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
            if os.name == "nt"
            else set()
        )
        self._environment_allowlist = frozenset(
            {*required_environment, *environment_allowlist}
        )
        self._limits = limits or WorkerLimits()
        self._cwd = Path(cwd).resolve() if cwd is not None else None
        self._grace = terminate_grace_seconds
        self._bubblewrap = bubblewrap
        self._workspace_parent: Path | None = None
        if action_policy is not None and not isinstance(action_policy, ActionPolicy):
            raise TypeError("action_policy must be an ActionPolicy or None.")
        self._action_policy = action_policy
        self._plugin_dispatch_consumer: PluginDispatchConsumer | None = None
        if bubblewrap:
            if sys.platform != "linux":
                raise RuntimeError("bubblewrap isolation is supported only on Linux")
            if cwd is not None:
                raise ValueError(
                    "Bubblewrap does not accept execution.worker.cwd; "
                    "configure workspace_parent instead."
                )
            if workspace_parent is None:
                raise ValueError(
                    "Bubblewrap requires an existing trusted workspace_parent."
                )
            supplied_parent = Path(workspace_parent)
            if supplied_parent.is_symlink():
                raise ValueError("Bubblewrap workspace_parent must not be a symlink.")
            try:
                resolved_parent = supplied_parent.resolve(strict=True)
            except OSError as exc:
                raise ValueError(
                    "Bubblewrap workspace_parent must be an existing directory."
                ) from exc
            if not resolved_parent.is_dir():
                raise ValueError(
                    "Bubblewrap workspace_parent must be an existing directory."
                )
            package_root = Path(__file__).resolve().parents[1]
            if (
                resolved_parent == package_root
                or package_root in resolved_parent.parents
            ):
                raise ValueError(
                    "Bubblewrap workspace_parent must be outside the Sentinel package."
                )
            parent_metadata = resolved_parent.stat()
            if parent_metadata.st_uid != os.geteuid():
                raise ValueError(
                    "Bubblewrap workspace_parent must be owned by the Sentinel user."
                )
            if stat.S_IMODE(parent_metadata.st_mode) & 0o022:
                raise ValueError(
                    "Bubblewrap workspace_parent must not be group- or "
                    "world-writable."
                )
            if not os.access(resolved_parent, os.W_OK | os.X_OK):
                raise ValueError(
                    "Bubblewrap workspace_parent must be writable by Sentinel."
                )
            self._workspace_parent = resolved_parent
            if shutil.which("bwrap") is None:
                raise RuntimeError("bubblewrap (bwrap) is required for OS sandboxing")
        elif workspace_parent is not None:
            raise ValueError(
                "workspace_parent is only valid when Bubblewrap is enabled."
            )

    @property
    def limits(self) -> WorkerLimits:
        return self._limits

    @property
    def action_policy(self) -> ActionPolicy | None:
        """Return the injected policy used to authorize worker launches."""
        return self._action_policy

    def execute(
        self,
        callable_ref: str,
        *args: Any,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
        timeout: float = 30.0,
        **kwargs: Any,
    ) -> Any:
        """Run a worker operation through its fixed ActionPolicy operation."""
        return self._execute_authorized(
            callable_ref,
            *args,
            identity=identity,
            approval=approval,
            origin=origin,
            operation="worker:execute@1",
            action_context=None,
            timeout=timeout,
            **kwargs,
        )

    def _execute_plugin_hook(
        self,
        callable_ref: str,
        *,
        identity: SecurityIdentity,
        approval: ActionApproval | None,
        origin: ActionOrigin,
        plugin_name: str,
        plugin_version: str,
        hook: str,
        expected_source_sha256: str | None,
        dependency_hashes: Mapping[str, str] | None = None,
        permit: PluginHookPermit,
        timeout: float,
        cancel_event: Event | None = None,
        publisher_id: str | None = None,
        key_id: str | None = None,
        manifest_digest: str | None = None,
    ) -> Any:
        """Admit one registered isolated lifecycle hook for its exact plugin."""
        consumer = self._plugin_dispatch_consumer
        if consumer is None:
            raise PermissionError("Plugin dispatch is not configured.")
        consumer.consume(
            permit,
            identity=identity,
            plugin_id=plugin_name,
            version=plugin_version,
            hook=hook,
            reference=callable_ref,
            digest=expected_source_sha256,
            origin=origin,
            publisher_id=publisher_id,
            key_id=key_id,
            manifest_digest=manifest_digest,
        )
        action_context: dict[str, object] = {
            "plugin_name": plugin_name,
            "plugin_version": plugin_version,
            "hook": hook,
        }
        if manifest_digest is not None:
            action_context.update(
                publisher_id=publisher_id,
                key_id=key_id,
                manifest_digest=manifest_digest,
            )
        return self._execute_authorized(
            callable_ref,
            identity=identity,
            approval=approval,
            origin=origin,
            operation=f"plugin:{plugin_name}:hook:{hook}@{plugin_version}",
            action_context=action_context,
            timeout=timeout,
            plugin_name=plugin_name,
            expected_source_sha256=expected_source_sha256,
            dependency_hashes=dependency_hashes,
        )

    def _execute_plugin_operation(
        self,
        callable_ref: str,
        *,
        identity: SecurityIdentity,
        origin: ActionOrigin,
        plugin_id: str,
        plugin_version: str,
        operation_id: str,
        arguments: Mapping[str, Any],
        expected_source_sha256: str,
        dependency_hashes: Mapping[str, str],
        permit: PluginHookPermit,
        timeout: float,
        cancel_event: Event | None = None,
        publisher_id: str | None = None,
        key_id: str | None = None,
        manifest_digest: str | None = None,
    ) -> Any:
        """Run one registered operation through the private plugin adapter."""
        consumer = self._plugin_dispatch_consumer
        if consumer is None:
            raise PermissionError("Plugin dispatch is not configured.")
        consumer.consume(
            permit,
            identity=identity,
            plugin_id=plugin_id,
            version=plugin_version,
            hook=f"operation:{operation_id}",
            reference=callable_ref,
            digest=expected_source_sha256,
            origin=origin,
            publisher_id=publisher_id,
            key_id=key_id,
            manifest_digest=manifest_digest,
        )
        action_context: dict[str, object] = {
            "plugin_id": plugin_id,
            "plugin_version": plugin_version,
            "operation_id": operation_id,
        }
        if manifest_digest is not None:
            action_context.update(
                publisher_id=publisher_id,
                key_id=key_id,
                manifest_digest=manifest_digest,
            )
        return self._execute_authorized(
            callable_ref,
            identity=identity,
            origin=origin,
            operation=(
                f"plugin:{plugin_id}:operation:{operation_id}@{plugin_version}"
            ),
            action_context=action_context,
            expected_source_sha256=expected_source_sha256,
            dependency_hashes=dependency_hashes,
            timeout=timeout,
            cancel_event=cancel_event,
            arguments=dict(arguments),
        )

    def _configure_plugin_dispatch_consumer(
        self,
        consumer: PluginDispatchConsumer,
    ) -> None:
        """Bind the one plugin service allowed to dispatch hooks here."""
        if not isinstance(consumer, PluginDispatchConsumer):
            raise TypeError("consumer must be a PluginDispatchConsumer.")
        if self._plugin_dispatch_consumer is not None:
            raise RuntimeError("Plugin dispatch is already configured.")
        self._plugin_dispatch_consumer = consumer

    def _execute_authorized(
        self,
        callable_ref: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Run one operation with a disposable Bubblewrap workspace."""
        reserved = {"_worker_cwd", "_worker_package_source"}.intersection(kwargs)
        if reserved:
            name = sorted(reserved)[0]
            raise TypeError(f"{name} is reserved for internal worker use.")

        if not self._bubblewrap:
            return self._execute_authorized_impl(
                callable_ref, *args, **kwargs
            )

        workspace_parent = self._workspace_parent
        if workspace_parent is None:
            raise ProcessError("Bubblewrap workspace configuration is unavailable.")

        root = Path(
            tempfile.mkdtemp(
                prefix="sentinel-worker-",
                dir=workspace_parent,
            )
        )
        workspace = root / "workspace"
        package_source = root / "source"

        try:
            workspace.mkdir(mode=0o700)
            _create_package_snapshot(package_source)
            result = self._execute_authorized_impl(
                callable_ref,
                *args,
                _worker_cwd=workspace,
                _worker_package_source=package_source,
                **kwargs,
            )
        except BaseException as exc:
            if getattr(exc, "_sentinel_retain_workspace", False):
                exc.add_note(
                    "Bubblewrap workspace and package snapshot retained because "
                    f"worker termination could not be confirmed: {root}"
                )
            else:
                try:
                    shutil.rmtree(root)
                except OSError as cleanup_error:
                    exc.add_note(
                        f"Bubblewrap temporary directory cleanup failed; "
                        f"retained at {root}: {cleanup_error!r}"
                    )
            raise

        try:
            shutil.rmtree(root)
        except OSError as cleanup_error:
            raise ProcessError(
                f"Bubblewrap temporary directory cleanup failed: {root}"
            ) from cleanup_error

        return result

    def _execute_authorized_impl(
        self,
        callable_ref: str,
        *args: Any,
        identity: SecurityIdentity | None = None,
        approval: ActionApproval | None = None,
        origin: ActionOrigin = ActionOrigin.USER,
        operation: str = "worker:execute@1",
        action_context: Mapping[str, Any] | None = None,
        expected_source_sha256: str | None = None,
        dependency_hashes: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        cancel_event: Event | None = None,
        _worker_cwd: Path | None = None,
        _worker_package_source: Path | None = None,
        **kwargs: Any,
    ) -> Any:
        """Execute an allowlisted ``module:callable`` reference."""
        self._validate_reference(callable_ref)
        if expected_source_sha256 is not None and (
            len(expected_source_sha256) != 64
            or any(char not in "0123456789abcdef" for char in expected_source_sha256)
        ):
            raise ValueError("expected_source_sha256 must be lowercase SHA-256.")
        dependency_snapshot = (
            {} if dependency_hashes is None else dict(dependency_hashes)
        )
        if any(
            not isinstance(module, str)
            or not module
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            for module, digest in dependency_snapshot.items()
        ):
            raise ValueError("dependency_hashes must map modules to SHA-256 values.")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout must be greater than zero.")

        policy = self._action_policy
        if policy is None:
            raise ActionPolicyError("Worker execution requires an action policy.")
        if not isinstance(origin, ActionOrigin):
            raise TypeError("origin must be an ActionOrigin.")
        if not isinstance(operation, str) or not operation.strip():
            raise ValueError("operation must be a non-empty string.")
        if cancel_event is not None and not isinstance(cancel_event, Event):
            raise TypeError("cancel_event must be a threading.Event or None.")
        # Capture every execution option and caller value before authorization.
        limits = self._limits
        cwd = _worker_cwd if self._bubblewrap else self._cwd
        if self._bubblewrap and cwd is None:
            raise ProcessError("Bubblewrap execution requires a private workspace.")
        package_source = _worker_package_source
        if self._bubblewrap:
            if package_source is None:
                raise ProcessError(
                    "Bubblewrap execution requires a private package snapshot."
                )
            try:
                package_source = package_source.resolve(strict=True)
            except OSError as exc:
                raise ProcessError(
                    "Bubblewrap package snapshot is unavailable."
                ) from exc
            if not package_source.is_dir():
                raise ProcessError(
                    "Bubblewrap package snapshot must be a directory."
                )
        grace = self._grace
        bubblewrap = self._bubblewrap
        environment_allowlist = self._environment_allowlist
        try:
            supplied_invocation = json.dumps(
                {"callable": callable_ref, "args": list(args), "kwargs": kwargs},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ProcessError("Worker arguments must be JSON-serializable.") from exc
        invocation = json.loads(supplied_invocation)
        try:
            context_snapshot = json.loads(
                json.dumps(
                    {} if action_context is None else dict(action_context),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            )
        except (TypeError, ValueError) as exc:
            raise ProcessError(
                "Worker action context must be JSON-serializable."
            ) from exc
        environment = {
            name: os.environ[name]
            for name in environment_allowlist
            if name in os.environ
        }
        environment_fingerprint = hashlib.sha256(
            json.dumps(
                environment,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        try:
            executable = Path(sys.executable).resolve(strict=True)
        except OSError as exc:
            raise ProcessError("Configured Python executable is unavailable.") from exc
        bubblewrap_executable: Path | None = None
        if bubblewrap:
            located = shutil.which("bwrap")
            if located is None:
                raise ProcessError("Configured worker containment is unavailable.")
            bubblewrap_executable = Path(located).resolve(strict=True)

        action_arguments: dict[str, Any] = {
            "invocation": invocation,
            "context": context_snapshot,
            "timeout_seconds": float(timeout),
            "python_executable": str(executable),
            "working_directory": str(cwd) if cwd is not None else None,
            "environment_names": sorted(environment),
            "environment_fingerprint": environment_fingerprint,
            "limits": asdict(limits),
            "containment": "bubblewrap" if bubblewrap else "process-only",
            "containment_executable": (
                str(bubblewrap_executable)
                if bubblewrap_executable is not None
                else None
            ),
        }
        if expected_source_sha256 is not None:
            action_arguments["expected_source_sha256"] = expected_source_sha256
        if dependency_snapshot:
            action_arguments["dependency_hashes"] = dependency_snapshot

        action = ProposedAction(
            principal_id=identity.id if identity is not None else "anonymous",
            action_type=ActionType.WORKER,
            operation=operation,
            resource=callable_ref,
            origin=origin,
            arguments=action_arguments,
        )
        admitted_invocation = _thaw_json(action.arguments["invocation"])
        request = {
            **admitted_invocation,
            "max_output_chars": limits.max_output_chars,
            "max_result_bytes": limits.max_result_bytes,
        }
        if expected_source_sha256 is not None:
            request["expected_source_sha256"] = expected_source_sha256
        if dependency_snapshot:
            request["dependency_hashes"] = dependency_snapshot
        payload = json.dumps(request, ensure_ascii=False, allow_nan=False).encode(
            "utf-8"
        )
        if len(payload) > limits.max_request_bytes:
            raise ProcessError("Worker request exceeded the configured size limit.")
        receipt = policy.authorize_and_issue_receipt(
            identity,
            action,
            approval=approval,
        )
        policy.consume_receipt(receipt, identity, action)
        policy.record_execution_started(identity, action, approval=approval)

        if cancel_event is not None and cancel_event.is_set():
            policy.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="cancelled_before_launch",
                approval=approval,
            )
            raise TaskCancelledError("Isolated worker was cancelled before launch.")

        process: subprocess.Popen[bytes] | None = None
        job: _WindowsJob | None = None
        communication_started = False
        try:
            process = self._start_worker(
                executable=executable,
                environment=environment,
                limits=limits,
                cwd=cwd,
                bubblewrap_executable=bubblewrap_executable,
                package_source=package_source,
            )
            if os.name == "nt":
                job = _WindowsJob(process.pid, limits)
            else:
                self._apply_posix_limits(process.pid)
            communication_started = True
            stdout, exceeded = self._communicate_bounded(
                process,
                payload,
                limits.max_result_bytes,
                timeout=min(
                    float(action.arguments["timeout_seconds"]),
                    float(limits.cpu_seconds) + 1.0,
                ),
                job=job,
                grace=grace,
                cancel_event=cancel_event,
            )
            if exceeded:
                raise ProcessError(
                    "Worker response exceeded the configured size limit."
                )
            try:
                response = json.loads(stdout.decode("utf-8", errors="strict"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ProcessError(
                    "Worker returned an invalid protocol response."
                ) from exc
            if (
                not isinstance(response, dict)
                or not isinstance(response.get("ok"), bool)
            ):
                raise ProcessError("Worker returned an invalid protocol response.")
            if not response["ok"]:
                raise ProcessError("Worker execution failed.")
            if "result" not in response:
                raise ProcessError("Worker returned an invalid protocol response.")
            result = response["result"]
        except ExecutionTimeoutError:
            policy.record_outcome(
                identity, action, succeeded=False, detail="timeout", approval=approval
            )
            raise
        except TaskCancelledError:
            policy.record_outcome(
                identity,
                action,
                succeeded=False,
                detail="cancelled",
                approval=approval,
            )
            raise
        except BaseException:
            policy.record_outcome(
                identity,
                action,
                succeeded=False,
                detail=("launch_error" if process is None else "execution_failed"),
                approval=approval,
            )
            raise
        finally:
            cleanup_errors: list[Exception] = []
            termination_failed = False
            if process is not None:
                try:
                    self._terminate(process, job, grace)
                except Exception as exc:
                    termination_failed = True
                    cleanup_errors.append(exc)
            if job is not None:
                try:
                    job.close()
                except Exception as exc:
                    cleanup_errors.append(exc)
            if process is not None and not communication_started:
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None and not stream.closed:
                        try:
                            stream.close()
                        except OSError as exc:
                            cleanup_errors.append(exc)

            if cleanup_errors:
                active_error = sys.exception()
                if active_error is not None:
                    if termination_failed:
                        _mark_workspace_retention(active_error)
                    for cleanup_error in cleanup_errors:
                        active_error.add_note(
                            f"Worker cleanup also failed: {cleanup_error!r}"
                        )
                else:
                    cleanup_failure = ProcessError(
                        "Worker cleanup failed."
                    )
                    if termination_failed:
                        _mark_workspace_retention(cleanup_failure)
                    for cleanup_error in cleanup_errors:
                        cleanup_failure.add_note(repr(cleanup_error))
                    raise cleanup_failure from cleanup_errors[0]
        policy.record_outcome(
            identity, action, succeeded=True, detail="completed", approval=approval
        )
        return result

    def _communicate_bounded(
        self,
        process: subprocess.Popen[bytes],
        payload: bytes,
        output_limit: int,
        *,
        timeout: float,
        job: _WindowsJob | None,
        grace: float,
        cancel_event: Event | None = None,
    ) -> tuple[bytes, bool]:
        """Send one request and drain stdout without unbounded parent buffering."""
        worker_stdin = process.stdin
        worker_stdout = process.stdout
        if worker_stdin is None or worker_stdout is None:
            raise ProcessError("Worker pipes were not created.")
        output = bytearray()
        output_exceeded = Event()
        termination_errors: list[Exception] = []

        def write_request() -> None:
            try:
                worker_stdin.write(payload)
                worker_stdin.flush()
            except OSError:
                pass
            finally:
                worker_stdin.close()

        def drain_output() -> None:
            while True:
                chunk = worker_stdout.read(64 * 1024)
                if not chunk:
                    return
                available = output_limit - len(output)
                if len(chunk) > available:
                    if available > 0:
                        output.extend(chunk[:available])
                    if not output_exceeded.is_set():
                        output_exceeded.set()
                        try:
                            self._terminate(process, job, grace)
                        except Exception as exc:
                            # Report reader-thread termination failures
                            # to the caller after both I/O threads join.
                            termination_errors.append(exc)
                    continue
                if not output_exceeded.is_set():
                    output.extend(chunk)

        writer = Thread(target=write_request, name="sentinel-worker-stdin", daemon=True)
        reader = Thread(target=drain_output, name="sentinel-worker-stdout", daemon=True)
        writer_started = False
        reader_started = False
        deadline = time.monotonic() + timeout
        try:
            writer.start()
            writer_started = True
            reader.start()
            reader_started = True
            while process.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    self._terminate(process, job, grace)
                    raise TaskCancelledError(
                        "Isolated worker was cancelled.",
                        side_effect_possible=True,
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._terminate(process, job, grace)
                    raise ExecutionTimeoutError(
                        "Isolated worker exceeded its configured deadline."
                    )
                try:
                    process.wait(
                        timeout=min(
                            remaining,
                            0.05 if cancel_event is not None else remaining,
                        )
                    )
                except subprocess.TimeoutExpired:
                    continue
        finally:
            active_error = sys.exception()
            try:
                if process.poll() is not None or not (
                    writer_started and reader_started
                ):
                    self._terminate(process, job, grace)
            except Exception as cleanup_error:
                if active_error is None:
                    raise
                active_error.add_note(
                    f"Worker termination during I/O cleanup also failed: "
                    f"{cleanup_error!r}"
                )
            finally:
                io_cleanup_errors: list[Exception] = []
                if writer_started:
                    try:
                        writer.join(timeout=grace + 1.0)
                    except Exception as cleanup_error:
                        io_cleanup_errors.append(cleanup_error)
                else:
                    try:
                        if not worker_stdin.closed:
                            worker_stdin.close()
                    except Exception as cleanup_error:
                        io_cleanup_errors.append(cleanup_error)
                if reader_started:
                    try:
                        reader.join(timeout=grace + 1.0)
                    except Exception as cleanup_error:
                        io_cleanup_errors.append(cleanup_error)
                else:
                    try:
                        if not worker_stdout.closed:
                            worker_stdout.close()
                    except Exception as cleanup_error:
                        io_cleanup_errors.append(cleanup_error)
                if reader_started and not reader.is_alive():
                    try:
                        worker_stdout.close()
                    except Exception as cleanup_error:
                        io_cleanup_errors.append(cleanup_error)
                if io_cleanup_errors:
                    if active_error is not None:
                        for cleanup_error in io_cleanup_errors:
                            active_error.add_note(
                                f"Worker pipe cleanup also failed: {cleanup_error!r}"
                            )
                    else:
                        cleanup_failure = ProcessError(
                            "Worker I/O cleanup failed."
                        )
                        for cleanup_error in io_cleanup_errors:
                            cleanup_failure.add_note(repr(cleanup_error))
                        raise cleanup_failure from io_cleanup_errors[0]
        if (reader_started and reader.is_alive()) or (
            writer_started and writer.is_alive()
        ):
            raise ProcessError("Worker I/O did not stop after process termination.")
        if termination_errors:
            raise ProcessError(
                "Worker termination failed after output limit was exceeded."
            ) from termination_errors[0]
        return bytes(output), output_exceeded.is_set()

    def _validate_reference(self, callable_ref: str) -> str:
        if not isinstance(callable_ref, str) or ":" not in callable_ref:
            raise ValueError("callable_ref must use 'module:qualified_name'.")
        module_name, qualified_name = callable_ref.split(":", 1)
        if not qualified_name or "<locals>" in qualified_name:
            raise ValueError(
                "Worker callable must be an importable module-level function."
            )
        if not any(
            module_name == allowed or module_name.startswith(allowed + ".")
            for allowed in self._allowed_modules
        ):
            raise PermissionError(
                f"Worker module '{module_name}' is not in the configured allowlist."
            )
        return module_name

    def _start_worker(
        self,
        *,
        executable: Path,
        environment: dict[str, str],
        limits: WorkerLimits,
        cwd: Path | None,
        bubblewrap_executable: Path | None,
        package_source: Path | None = None,
    ) -> subprocess.Popen[bytes]:
        # Do not forward arbitrary parent credentials or runtime settings.
        # Callers must explicitly allow additional names for a trusted worker.
        env = dict(environment)
        if os.name == "posix":
            env.update({
                "SENTINEL_WORKER_CPU_SECONDS": str(limits.cpu_seconds),
                "SENTINEL_WORKER_MEMORY_BYTES": str(limits.memory_bytes),
                "SENTINEL_WORKER_FILE_SIZE_BYTES": str(limits.file_size_bytes),
                "SENTINEL_WORKER_OPEN_FILES": str(limits.open_files),
            })
        try:
            command = [str(executable), "-m", "sentinel.execution.worker"]
            if bubblewrap_executable is not None:
                assert cwd is not None
                command = [
                    *_bubblewrap_profile(
                        bubblewrap_executable,
                        executable=executable,
                        cwd=cwd,
                        package_source=package_source,
                    ),
                    "--",
                    *command,
                ]
            return subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=False,
                cwd=cwd,
                env=env,
                shell=False,
                start_new_session=(os.name == "posix"),
                creationflags=(
                    cast(int, getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
                    | 0x00000004  # CREATE_SUSPENDED
                    if os.name == "nt"
                    else 0
                ),
            )
        except OSError as exc:
            raise ProcessError("Could not start isolated worker.") from exc

    def _apply_posix_limits(self, pid: int) -> None:
        # The worker applies rlimits before reading the request or importing
        # any user module. This method remains as a platform-specific hook.
        del pid

    def _terminate(
        self,
        process: subprocess.Popen[bytes],
        job: Any,
        grace: float,
    ) -> None:
        # Kill the containment group even if the worker leader has already
        # exited: a descendant may still hold inherited protocol pipe handles.
        if job is not None:
            job.terminate()
        elif os.name == "posix":
            try:
                getattr(os, "killpg")(process.pid, signal.SIGTERM)  # noqa: B009
            except (ProcessLookupError, PermissionError):
                # macOS can report EPERM when the worker leader has exited
                # and the process group is no longer signalable.
                if process.poll() is None:
                    raise
            if process.poll() is None:
                try:
                    process.wait(timeout=grace)
                except subprocess.TimeoutExpired:
                    pass
            try:
                getattr(os, "killpg")(process.pid, getattr(signal, "SIGKILL"))  # noqa: B009
            except (ProcessLookupError, PermissionError):
                # macOS may deny a second signal after the worker leader has
                # exited and the process group is no longer signalable.
                if process.poll() is None:
                    raise
        elif process.poll() is None:
            process.terminate()

        if process.poll() is None:
            try:
                process.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _resume_suspended_worker(pid: int) -> None:
    """Resume the suspended primary thread after Job Object assignment."""
    if os.name != "nt":
        raise OSError("Suspended worker resume is Windows-only.")
    import ctypes
    from ctypes import wintypes

    ctypes_api = cast(Any, ctypes)
    win_dll = cast(Callable[..., Any], ctypes_api.WinDLL)
    win_error = cast(Callable[[int], OSError], ctypes_api.WinError)
    get_last_error = cast(Callable[[], int], ctypes_api.get_last_error)
    kernel32 = win_dll("kernel32", use_last_error=True)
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
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    class ThreadEntry32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000004, 0)
    invalid_handle = ctypes.c_void_p(-1).value
    if not snapshot or snapshot == invalid_handle:
        raise win_error(get_last_error())
    thread_handle: Any = None
    try:
        entry = ThreadEntry32()
        entry.dwSize = ctypes.sizeof(ThreadEntry32)
        found = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        thread_id: int | None = None
        while found:
            if entry.th32OwnerProcessID == pid:
                thread_id = int(entry.th32ThreadID)
                break
            found = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        if thread_id is None:
            raise OSError("Could not locate the suspended worker thread.")
        thread_handle = kernel32.OpenThread(0x0002, False, thread_id)
        if not thread_handle:
            raise win_error(get_last_error())
    finally:
        if not kernel32.CloseHandle(snapshot):
            if thread_handle:
                kernel32.CloseHandle(thread_handle)
            raise win_error(get_last_error())

    try:
        previous_suspend_count = kernel32.ResumeThread(thread_handle)
        if previous_suspend_count == 0xFFFFFFFF:
            raise win_error(get_last_error())
        if previous_suspend_count != 1:
            raise OSError(
                "Worker primary thread was not in the expected suspended state "
                f"(count={previous_suspend_count})."
            )
    finally:
        if not kernel32.CloseHandle(thread_handle):
            raise win_error(get_last_error())


class _WindowsJob:
    """Windows Job Object with kill-on-close, memory and CPU time limits."""

    def __init__(self, pid: int, limits: WorkerLimits) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        ctypes_api = cast(Any, ctypes)
        get_last_error = cast(Callable[[], int], ctypes_api.get_last_error)
        win_dll = cast(Callable[..., Any], ctypes_api.WinDLL)
        self._kernel32 = win_dll("kernel32", use_last_error=True)
        self._kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        self._kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self._kernel32.OpenProcess.restype = wintypes.HANDLE
        self._kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, wintypes.INT, ctypes.c_void_p, wintypes.DWORD,
        ]
        self._kernel32.SetInformationJobObject.restype = wintypes.BOOL
        self._kernel32.AssignProcessToJobObject.argtypes = [
            wintypes.HANDLE, wintypes.HANDLE,
        ]
        self._kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        self._kernel32.TerminateJobObject.argtypes = [
            wintypes.HANDLE, wintypes.UINT,
        ]
        self._kernel32.TerminateJobObject.restype = wintypes.BOOL
        self._handle = self._kernel32.CreateJobObjectW(None, None)
        if not self._handle:
            raise OSError(get_last_error(), "CreateJobObjectW failed")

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
        info.BasicLimitInformation.LimitFlags = (
            0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | 0x00000100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | 0x00000002  # JOB_OBJECT_LIMIT_PROCESS_TIME
            | 0x00000008  # JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        )
        info.BasicLimitInformation.PerProcessUserTimeLimit = (
            limits.cpu_seconds * 10_000_000
        )
        info.BasicLimitInformation.ActiveProcessLimit = 16
        info.ProcessMemoryLimit = limits.memory_bytes
        if not self._kernel32.SetInformationJobObject(
            self._handle, 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            error = OSError(
                get_last_error(), "SetInformationJobObject failed"
            )
            self._close_preserving_error(error)
            raise error

        access = 0x0100 | 0x0001  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        process_handle = self._kernel32.OpenProcess(access, False, pid)
        if not process_handle:
            error = OSError(get_last_error(), "OpenProcess failed")
            self._close_preserving_error(error)
            raise error

        try:
            if not self._kernel32.AssignProcessToJobObject(
                self._handle,
                process_handle,
            ):
                raise OSError(
                    get_last_error(),
                    "AssignProcessToJobObject failed",
                )
        except BaseException as error:
            try:
                if not self._kernel32.CloseHandle(process_handle):
                    raise OSError(
                        get_last_error(), "CloseHandle(process) failed"
                    )
            except OSError as cleanup_error:
                error.add_note(
                    f"Closing the process handle also failed: {cleanup_error!r}"
                )
            self._close_preserving_error(error)
            raise
        else:
            if not self._kernel32.CloseHandle(process_handle):
                close_error = OSError(
                    get_last_error(), "CloseHandle(process) failed"
                )
                self._close_preserving_error(close_error)
                raise close_error
        try:
            _resume_suspended_worker(pid)
        except BaseException as error:
            self._close_preserving_error(error)
            raise

    def _close_preserving_error(self, error: BaseException) -> None:
        try:
            self.close()
        except OSError as cleanup_error:
            error.add_note(
                f"Closing the partially initialized Job Object failed: "
                f"{cleanup_error!r}"
            )

    def _last_error(self) -> int:
        ctypes_api = cast(Any, self._ctypes)
        get_last_error = cast(Callable[[], int], ctypes_api.get_last_error)
        return get_last_error()

    def terminate(self) -> None:
        if self._handle and not self._kernel32.TerminateJobObject(
            self._handle, 1
        ):
            error_code = self._last_error()
            raise OSError(error_code, "TerminateJobObject failed")

    def close(self) -> None:
        if self._handle:
            if not self._kernel32.CloseHandle(self._handle):
                error_code = self._last_error()
                raise OSError(error_code, "CloseHandle(Job Object) failed")
            self._handle = None


def _thaw_json(value: Any) -> Any:
    """Reconstruct independent JSON values from ActionPolicy's frozen data."""
    if isinstance(value, Mapping):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return value
