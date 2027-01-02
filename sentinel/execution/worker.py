"""Child-process entry point for Sentinel isolated callable execution.

This module is intentionally small: it accepts one JSON request on stdin and
writes one JSON response on stdout. User callable output is redirected to
bounded in-memory sinks so it cannot corrupt the protocol.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.abc
import importlib.util
import io
import json
import os
import stat
import sys
from collections.abc import Callable, Sequence
from importlib.machinery import ModuleSpec, PathFinder
from pathlib import Path
from types import ModuleType
from typing import Any, cast


class _BoundedSink(io.TextIOBase):
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.parts: list[str] = []
        self.size = 0
        self.truncated = False

    def write(self, value: str) -> int:
        if not isinstance(value, str):
            value = str(value)
        remaining = self.limit - self.size
        if remaining > 0:
            retained = value[:remaining]
            self.parts.append(retained)
            self.size += len(retained)
        if len(value) > remaining:
            self.truncated = True
        return len(value)

    def flush(self) -> None:
        return None

    def render(self) -> str:
        value = "".join(self.parts)
        if self.truncated:
            value += "\\n[Sentinel: worker output truncated]"
        return value


def _read_pinned_source(path_value: str | Path, expected_sha256: str) -> bytes:
    """Read one pinned source file without following a final-component link.

    The digest is checked against bytes read from the opened descriptor. The
    descriptor identity is compared with the path before and after the read so
    a concurrent path replacement fails closed rather than changing the file
    whose contents are executed.
    """
    path = Path(path_value)
    try:
        before = path.lstat()
    except OSError as exc:
        raise ImportError("Pinned plugin source is unavailable.") from exc
    attributes = getattr(before, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if (
        stat.S_ISLNK(before.st_mode)
        or (attributes & reparse_flag)
        or not stat.S_ISREG(before.st_mode)
    ):
        raise ImportError("Pinned plugin source is not a regular file.")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = -1
    try:
        descriptor = os.open(path, flags)
        opened = os.fstat(descriptor)
        opened_attributes = getattr(opened, "st_file_attributes", 0)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened_attributes & reparse_flag)
            or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise ImportError("Pinned plugin source changed while opening.")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > 16 * 1024 * 1024:
                raise ImportError("Pinned plugin source exceeds the size limit.")
            chunks.append(chunk)
        after = path.lstat()
        if (
            stat.S_ISLNK(after.st_mode)
            or (getattr(after, "st_file_attributes", 0) & reparse_flag)
            or (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino)
        ):
            raise ImportError("Pinned plugin source changed while reading.")
        source = b"".join(chunks)
    except OSError as exc:
        raise ImportError("Pinned plugin source could not be read safely.") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    if hashlib.sha256(source).hexdigest() != expected_sha256:
        raise ImportError("Plugin source does not match trusted content.")
    return source


class _PinnedSourceLoader(importlib.abc.Loader):
    def __init__(self, origin: str, expected_sha256: str) -> None:
        self._origin = origin
        self._expected = expected_sha256

    def create_module(self, spec: ModuleSpec) -> ModuleType | None:
        return None

    def exec_module(self, module: ModuleType) -> None:
        path = Path(self._origin)
        source = _read_pinned_source(path, self._expected)
        exec(compile(source, str(path), "exec"), module.__dict__)  # nosec B102: source is read without following links and verified against its trusted SHA-256 digest.


class _PinnedDependencyFinder(importlib.abc.MetaPathFinder):
    def __init__(self, expected: dict[str, str]) -> None:
        self._expected = expected

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        expected = self._expected.get(fullname)
        if expected is None:
            return None
        search_path = path or [str(Path(item or ".").resolve()) for item in sys.path]
        spec = PathFinder.find_spec(fullname, search_path)
        if (
            spec is None
            or spec.origin is None
            or not spec.origin.endswith(".py")
            or Path(spec.origin).is_symlink()
        ):
            raise ImportError("Pinned plugin dependency source was not found.")
        loader = _PinnedSourceLoader(spec.origin, expected)
        return importlib.util.spec_from_file_location(
            fullname,
            spec.origin,
            loader=loader,
            submodule_search_locations=spec.submodule_search_locations,
        )


def _resolve_callable(
    reference: str,
    *,
    expected_sha256: str | None = None,
) -> Callable[..., Any]:
    module_name, separator, qualified_name = reference.partition(":")
    if not separator or not module_name or not qualified_name:
        raise ValueError("Callable reference must use 'module:qualified_name'.")
    if "<locals>" in qualified_name:
        raise ValueError("Local functions cannot be isolated worker entry points.")
    if expected_sha256 is None:
        value: Any = importlib.import_module(module_name)
    else:
        search_path = [str(Path(item or ".").resolve()) for item in sys.path]
        parts = module_name.split(".")
        parent_specs = []
        spec = None
        for index, _part in enumerate(parts):
            fullname = ".".join(parts[: index + 1])
            spec = PathFinder.find_spec(fullname, search_path)
            if spec is None:
                raise ValueError("Verified plugin source was not found.")
            if index < len(parts) - 1:
                locations = spec.submodule_search_locations
                if locations is None:
                    raise ValueError("Verified plugin parent is not a package.")
                parent_specs.append(spec)
                search_path = list(locations)
        if spec is None or spec.origin is None or not spec.origin.endswith(".py"):
            raise ValueError("Verified plugin entry point must be Python source.")
        source_path = os.path.abspath(spec.origin)
        try:
            source = _read_pinned_source(source_path, expected_sha256)
        except ImportError as exc:
            raise ValueError("Verified plugin source failed integrity checks.") from exc
        # Construct parent package objects without executing their __init__.py.
        # Only the digest-verified entry source is executed at this boundary.
        for parent_spec in parent_specs:
            parent = importlib.util.module_from_spec(parent_spec)
            sys.modules[parent_spec.name] = parent
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        exec(compile(source, source_path, "exec"), module.__dict__)  # nosec B102: source is read without following links and verified against its trusted SHA-256 digest.
        value = module
    for part in qualified_name.split("."):
        value = getattr(value, part)
    if not callable(value):
        raise TypeError("Resolved worker entry point is not callable.")
    return cast(Callable[..., Any], value)


def _apply_resource_limits() -> None:
    if os.name != "posix":
        return
    try:
        resource: Any = importlib.import_module("resource")

        cpu = int(os.environ.get("SENTINEL_WORKER_CPU_SECONDS", "30"))
        memory = int(
            os.environ.get(
                "SENTINEL_WORKER_MEMORY_BYTES",
                str(512 * 1024 * 1024),
            )
        )
        file_size = int(
            os.environ.get(
                "SENTINEL_WORKER_FILE_SIZE_BYTES",
                str(64 * 1024 * 1024),
            )
        )
        open_files = int(os.environ.get("SENTINEL_WORKER_OPEN_FILES", "64"))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
        # macOS reports a process-wide virtual address space that includes
        # large shared-library mappings. A small RLIMIT_AS can prevent even
        # the Python worker bootstrap from importing modules. Keep the other
        # POSIX limits there; enforce RLIMIT_AS on Linux and other POSIX hosts.
        if sys.platform != "darwin":
            resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_FSIZE, (file_size, file_size))
        resource.setrlimit(resource.RLIMIT_NOFILE, (open_files, open_files))
    except (ImportError, OSError, ValueError) as exc:
        raise RuntimeError("Could not apply required worker resource limits.") from exc


def main() -> int:
    result_limit = 1_048_576
    try:
        _apply_resource_limits()
        request = json.load(sys.stdin)
        if not isinstance(request, dict):
            raise ValueError("Worker request must be a JSON object.")
        reference = request["callable"]
        args = request.get("args", [])
        kwargs = request.get("kwargs", {})
        output_limit = request.get("max_output_chars", 16384)
        result_limit = request.get("max_result_bytes", 1_048_576)
        expected_sha256 = request.get("expected_source_sha256")
        dependency_hashes = request.get("dependency_hashes", {})
        if not isinstance(reference, str):
            raise TypeError("callable must be a string.")
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise TypeError("args must be a list and kwargs must be an object.")
        if isinstance(output_limit, bool) or not isinstance(output_limit, int):
            raise TypeError("max_output_chars must be an integer.")
        if output_limit <= 0:
            raise ValueError("max_output_chars must be positive.")
        if isinstance(result_limit, bool) or not isinstance(result_limit, int):
            raise TypeError("max_result_bytes must be an integer.")
        if result_limit <= 0:
            raise ValueError("max_result_bytes must be positive.")
        if expected_sha256 is not None and (
            not isinstance(expected_sha256, str)
            or len(expected_sha256) != 64
            or any(char not in "0123456789abcdef" for char in expected_sha256)
        ):
            raise ValueError("expected_source_sha256 must be lowercase SHA-256.")
        if not isinstance(dependency_hashes, dict) or any(
            not isinstance(module, str)
            or not isinstance(digest, str)
            or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            for module, digest in dependency_hashes.items()
        ):
            raise ValueError("dependency_hashes must map modules to SHA-256 values.")

        stdout_sink = _BoundedSink(output_limit)
        stderr_sink = _BoundedSink(output_limit)
        with (
            contextlib.redirect_stdout(stdout_sink),
            contextlib.redirect_stderr(stderr_sink),
        ):
            if dependency_hashes:
                sys.meta_path.insert(0, _PinnedDependencyFinder(dependency_hashes))
                # A module imported by worker bootstrap must not bypass the
                # pin-aware finder through sys.modules cache hits.
                pinned_roots = tuple(dependency_hashes)
                for loaded_name in tuple(sys.modules):
                    if any(
                        loaded_name == pinned
                        or loaded_name.startswith(pinned + ".")
                        or pinned.startswith(loaded_name + ".")
                        for pinned in pinned_roots
                    ):
                        sys.modules.pop(loaded_name, None)
            target = _resolve_callable(
                reference,
                expected_sha256=expected_sha256,
            )
            result = target(*args, **kwargs)
        response = {
            "ok": True,
            "result": result,
            "stdout": stdout_sink.render(),
            "stderr": stderr_sink.render(),
        }
    except BaseException as exc:
        response = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc)[:2048],
        }
    try:
        encoded = json.dumps(response, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        encoded = json.dumps({
            "ok": False,
            "error_type": "SerializationError",
            "error": "Worker result is not JSON-serializable.",
        })
    if len(encoded.encode("utf-8")) > result_limit:
        encoded = json.dumps({
            "ok": False,
            "error_type": "ResultLimitError",
            "error": "Worker result exceeded the configured size limit.",
        })
    sys.stdout.write(encoded)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
