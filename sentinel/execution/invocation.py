"""Immutable command and process invocations used at the policy boundary."""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sentinel.security.action_policy import (
    ActionOrigin,
    ActionType,
    ProposedAction,
)
from sentinel.security.identity import SecurityIdentity


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _environment_fingerprint(environment: tuple[tuple[str, str], ...]) -> str:
    encoded = json.dumps(
        dict(environment),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _working_directory(cwd: str | Path | None) -> Path:
    candidate = Path.cwd() if cwd is None else Path(cwd)
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Working directory could not be resolved.") from exc
    if not resolved.is_dir():
        raise ValueError("Working directory must be an existing directory.")
    return resolved


def resolve_executable_identity(
    executable: str,
    *,
    cwd: str | Path,
    environment: Mapping[str, str],
) -> str:
    """Resolve one executable against the captured cwd and environment.

    Windows batch files are excluded because they can involve shell
    interpretation even when a caller requests ``shell=False``.
    """
    if not isinstance(executable, str) or not executable or "\x00" in executable:
        raise ValueError("Executable must be a non-empty string without NULs.")

    working_directory = Path(cwd)
    if not working_directory.is_absolute():
        raise ValueError("cwd must be an absolute normalized path.")

    candidate_path = Path(executable)
    contains_path = (
        candidate_path.is_absolute()
        or os.sep in executable
        or (os.altsep is not None and os.altsep in executable)
    )

    candidates: list[Path] = []
    if contains_path:
        candidates.append(
            candidate_path
            if candidate_path.is_absolute()
            else working_directory / candidate_path
        )
    else:
        path_value = environment.get("PATH", os.defpath)
        path_entries = path_value.split(os.pathsep)
        if os.name == "nt":
            extensions = environment.get(
                "PATHEXT", ".COM;.EXE;.BAT;.CMD"
            ).split(";")
            extensions = [extension.lower() for extension in extensions]
            suffix = candidate_path.suffix.lower()
            if suffix:
                if suffix not in {".exe", ".com"}:
                    raise ValueError("Only native executable files are allowed.")
                names = [executable]
            else:
                names = [executable + extension for extension in extensions]
                names = [
                    name
                    for name in names
                    if Path(name).suffix.lower() in {".exe", ".com"}
                ]
        else:
            names = [executable]

        for entry in path_entries:
            directory = Path(entry) if entry else working_directory
            if not directory.is_absolute():
                directory = working_directory / directory
            for name in names:
                candidates.append(directory / name)

    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not resolved.is_file():
            continue
        if os.name == "nt":
            if resolved.suffix.lower() not in {".exe", ".com"}:
                continue
        elif not os.access(resolved, os.X_OK):
            continue
        return str(resolved)

    raise ValueError("Executable could not be resolved to a native binary.")


@dataclass(frozen=True, slots=True)
class NormalizedInvocation:
    """One immutable action snapshot shared by authorization and execution.

    Only platform-required environment variables and explicitly allowlisted
    additions are passed to the child. Canonical executable paths prevent a
    later PATH lookup, but do not prevent replacement of the file at that path
    between resolution and process creation. This is not an OS sandbox.
    """

    action: ProposedAction
    executable_path: str
    argv: tuple[str, ...]
    cwd: str
    environment: tuple[tuple[str, str], ...]
    options: tuple[tuple[str, str | int | float | bool | None], ...]

    def __post_init__(self) -> None:
        argv = tuple(self.argv)
        environment = tuple(self.environment)
        options = tuple(self.options)
        object.__setattr__(self, "argv", argv)
        object.__setattr__(self, "environment", environment)
        object.__setattr__(self, "options", options)

        if self.action.action_type not in {ActionType.COMMAND, ActionType.PROCESS}:
            raise TypeError("Invocation action must be a command or process.")
        if self.action.operation != self.action.action_type.value:
            raise ValueError("Invocation operation must match its action type.")
        if self.action.resource != self.executable_path:
            raise ValueError("Invocation resource must be its executable path.")
        if not Path(self.executable_path).is_absolute():
            raise ValueError("Executable path must be absolute.")
        if not argv or argv[0] != self.executable_path:
            raise ValueError("argv[0] must be the canonical executable path.")
        if any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in argv):
            raise ValueError("argv must contain non-empty strings without NULs.")
        if not Path(self.cwd).is_absolute():
            raise ValueError("Invocation cwd must be absolute.")
        if tuple(sorted(environment)) != environment:
            raise ValueError("Invocation environment must be sorted.")
        if any(
            not isinstance(key, str)
            or not isinstance(value, str)
            or not key
            or "\x00" in key
            or "\x00" in value
            for key, value in environment
        ):
            raise ValueError("Invocation environment contains invalid values.")
        if len({key for key, _ in environment}) != len(environment):
            raise ValueError("Invocation environment keys must be unique.")
        if tuple(sorted(options)) != options:
            raise ValueError("Invocation options must be sorted.")

        expected_arguments = {
            "argv": list(argv),
            "cwd": self.cwd,
            "environment_fingerprint": _environment_fingerprint(environment),
            "options": dict(options),
        }
        if _thaw(self.action.arguments) != expected_arguments:
            raise ValueError("Action arguments do not match the invocation.")

    @property
    def fingerprint(self) -> str:
        """Fingerprint the exact normalized values that will be executed."""
        return self.action.fingerprint

    def environment_dict(self) -> dict[str, str]:
        """Return a fresh environment copy for ``subprocess.Popen``."""
        return dict(self.environment)

    @property
    def timeout_seconds(self) -> float:
        """Return the validated timeout bound to this invocation."""
        value = dict(self.options).get("timeout")
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError("Invocation requires a finite positive timeout.")
        return float(value)

    @property
    def max_output_bytes(self) -> int:
        """Return the validated output bound bound to this invocation."""
        value = dict(self.options).get("max_output_bytes")
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError("Invocation requires a positive output limit.")
        return value


def _default_environment_allowlist() -> frozenset[str]:
    """Return the small set of environment variables needed by native tools."""
    common = {"PATH"}
    if os.name == "nt":
        common.update({"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATHEXT"})
    else:
        common.update({"LANG", "LC_ALL", "LC_CTYPE", "TZ"})
    return frozenset(common)


def normalize_invocation(
    command: Sequence[str],
    *,
    action_type: ActionType,
    identity: SecurityIdentity | None,
    cwd: str | Path | None,
    options: Mapping[str, str | int | float | bool | None],
    environment_allowlist: Collection[str] | None = None,
) -> NormalizedInvocation:
    """Capture caller inputs once and create the action that binds them."""
    if action_type not in {ActionType.COMMAND, ActionType.PROCESS}:
        raise TypeError("action_type must be COMMAND or PROCESS.")
    if isinstance(command, (str, bytes)):
        raise ValueError("Command must be a non-empty sequence of strings.")
    try:
        requested_argv = tuple(command)
    except TypeError as exc:
        raise ValueError("Command must be a non-empty sequence of strings.") from exc
    if not requested_argv or any(
        not isinstance(arg, str) or not arg or "\x00" in arg
        for arg in requested_argv
    ):
        raise ValueError("Command must be a non-empty sequence of strings.")

    working_directory = _working_directory(cwd)
    # Never pass the full Sentinel process environment to a child: it may
    # contain administrator credentials, API keys, or signing material.
    # Callers may explicitly extend this narrow platform baseline.
    if environment_allowlist is not None and (
        not isinstance(environment_allowlist, Collection)
        or isinstance(environment_allowlist, (str, bytes))
    ):
        raise TypeError("environment_allowlist must be a collection of names.")
    allowed_names = (
        _default_environment_allowlist()
        if environment_allowlist is None
        else _default_environment_allowlist() | frozenset(environment_allowlist)
    )
    if any(
        not isinstance(name, str)
        or not name
        or "=" in name
        or "\x00" in name
        for name in allowed_names
    ):
        raise ValueError("environment_allowlist must contain valid variable names.")
    if os.name == "nt":
        allowed_normalized = {name.casefold() for name in allowed_names}
        captured = {
            key: value for key, value in os.environ.items()
            if key.casefold() in allowed_normalized
        }
    else:
        captured = {
            key: value for key, value in os.environ.items()
            if key in allowed_names
        }
    environment = tuple(sorted(captured.items()))
    environment_mapping = dict(environment)
    executable_path = resolve_executable_identity(
        requested_argv[0],
        cwd=working_directory,
        environment=environment_mapping,
    )
    argv = (executable_path, *requested_argv[1:])
    normalized_options = tuple(sorted(options.items()))
    if any(
        not isinstance(key, str)
        or not key
        or not isinstance(value, (str, int, float, bool, type(None)))
        or (isinstance(value, float) and not math.isfinite(value))
        for key, value in normalized_options
    ):
        raise ValueError("Invocation options must contain finite scalar values.")
    if options.get("shell") is not False:
        raise ValueError("Shell execution is not supported.")
    if "timeout" in options:
        timeout = options["timeout"]
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("Invocation timeout must be finite and positive.")
    if "max_output_bytes" in options:
        output_limit = options["max_output_bytes"]
        if (
            isinstance(output_limit, bool)
            or not isinstance(output_limit, int)
            or output_limit <= 0
        ):
            raise ValueError("Invocation output limit must be a positive integer.")
    arguments = {
        "argv": list(argv),
        "cwd": str(working_directory),
        "environment_fingerprint": _environment_fingerprint(environment),
        "options": dict(normalized_options),
    }
    action = ProposedAction(
        principal_id=identity.id if identity is not None else "anonymous",
        action_type=action_type,
        operation=action_type.value,
        arguments=arguments,
        resource=executable_path,
        origin=ActionOrigin.USER,
    )
    return NormalizedInvocation(
        action=action,
        executable_path=executable_path,
        argv=argv,
        cwd=str(working_directory),
        environment=environment,
        options=normalized_options,
    )
