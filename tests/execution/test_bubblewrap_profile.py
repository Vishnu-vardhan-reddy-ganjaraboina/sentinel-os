import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from sentinel.execution.exceptions import ProcessError
from sentinel.execution.isolated_worker import IsolatedWorker, _bubblewrap_profile


@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only bubblewrap profile")
def test_bubblewrap_profile_fails_closed_when_dependency_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "sentinel.execution.isolated_worker.shutil.which", lambda _: None
    )
    with pytest.raises(RuntimeError, match="bubblewrap .* required"):
        IsolatedWorker(
            allowed_modules={"tests"},
            workspace_parent=tmp_path,
            bubblewrap=True,
        )


def test_package_snapshot_keeps_runtime_resources_and_excludes_backups(tmp_path):
    from sentinel.execution.isolated_worker import _create_package_snapshot

    source = tmp_path / "source-package"
    (source / "execution").mkdir(parents=True)
    (source / "configs").mkdir()
    (source / "__pycache__").mkdir()
    (source / "__init__.py").write_text("")
    (source / "execution" / "worker.py").write_text("# worker")
    (source / "configs" / "development.yaml").write_text("runtime: test")
    (source / "module.py.backup-20261217").write_text("backup")
    (source / "module.pyc").write_bytes(b"compiled")
    (source / "__pycache__" / "cached.pyc").write_bytes(b"cached")

    snapshot = _create_package_snapshot(tmp_path / "snapshot", source=source)

    assert (snapshot / "__init__.py").is_file()
    assert (snapshot / "execution" / "worker.py").is_file()
    assert (snapshot / "configs" / "development.yaml").is_file()
    assert not (snapshot / "module.py.backup-20261217").exists()
    assert not (snapshot / "module.pyc").exists()
    assert not (snapshot / "__pycache__").exists()


def test_package_snapshot_rejects_symlinks(tmp_path):
    from sentinel.execution.isolated_worker import _create_package_snapshot

    source = tmp_path / "source-package"
    (source / "execution").mkdir(parents=True)
    (source / "configs").mkdir()
    (source / "__init__.py").write_text("")
    (source / "execution" / "worker.py").write_text("# worker")
    (source / "configs" / "development.yaml").write_text("runtime: test")

    external = tmp_path / "external.txt"
    external.write_text("outside")
    try:
        (source / "linked.txt").symlink_to(external)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable on this platform")

    with pytest.raises(ProcessError, match="symlink"):
        _create_package_snapshot(tmp_path / "snapshot", source=source)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only bubblewrap profile")
def test_bubblewrap_profile_mounts_package_snapshot_read_only(tmp_path):
    package_source = tmp_path / "package"
    (package_source / "execution").mkdir(parents=True)
    (package_source / "configs").mkdir()
    (package_source / "__init__.py").write_text("")
    (package_source / "execution" / "worker.py").write_text("# worker")
    (package_source / "configs" / "development.yaml").write_text("runtime: test")

    command = _bubblewrap_profile(
        Path("/usr/bin/bwrap"),
        executable=Path(sys.executable).resolve(),
        cwd=tmp_path / "work",
        package_source=package_source,
    )

    assert "--ro-bind" in command
    mount_index = command.index("--ro-bind")
    assert command[mount_index + 1] != "/"
    assert any(
        command[index:index + 3] == [
            "--ro-bind", str(package_source.resolve()), "/opt/sentinel"
        ]
        for index in range(len(command) - 2)
    )
    assert command[command.index("--setenv") : command.index("--setenv") + 3] == [
        "--setenv", "PYTHONPATH", "/opt"
    ]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only bubblewrap profile")
def test_bubblewrap_profile_never_bind_mounts_host_root(tmp_path):
    command = _bubblewrap_profile(
        Path("/usr/bin/bwrap"),
        executable=Path(sys.executable).resolve(),
        cwd=tmp_path.resolve(),
    )

    assert "--ro-bind" in command
    assert not any(
        command[index : index + 3] == ["--ro-bind", "/", "/"]
        for index in range(len(command) - 2)
    )
    # Empty parent directories are safe; host directory trees must not be mounted.
    for host_directory in (str(Path("/home")), str(Path("/root"))):
        assert not any(
            command[index] in {"--ro-bind", "--bind"}
            and command[index + 1] == host_directory
            for index in range(len(command) - 2)
        )
    assert "--bind" in command
    assert "--chdir" in command

@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only bubblewrap profile")
def test_bubblewrap_never_mounts_root_when_python_prefix_is_root(monkeypatch):
    monkeypatch.setattr(sys, "prefix", "/")
    monkeypatch.setattr(sys, "base_prefix", "/")

    executable = Path("/usr/bin/python3")
    if not executable.exists():
        pytest.skip("System Python executable is unavailable.")

    command = _bubblewrap_profile(
        Path("/usr/bin/bwrap"),
        executable=executable.resolve(),
        cwd=Path("/tmp/sentinel-root-prefix-test/work"),
    )

    assert not any(
        command[index] in {"--ro-bind", "--bind"}
        and command[index + 1] == "/"
        for index in range(len(command) - 2)
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only bubblewrap profile")
def test_bubblewrap_tmp_worker_destination_is_created_after_tmpfs():
    cwd = Path("/tmp/sentinel-bubblewrap-profile-order/work")
    command = _bubblewrap_profile(
        Path("/usr/bin/bwrap"),
        executable=Path(sys.executable).resolve(),
        cwd=cwd,
    )

    tmpfs_index = command.index("--tmpfs")
    assert command[tmpfs_index + 1] == "/tmp"

    destination_parent = str(cwd.parent)
    destination_dir_index = next(
        index
        for index in range(len(command) - 1)
        if command[index : index + 2] == ["--dir", destination_parent]
    )

    bind_index = command.index("--bind")
    assert tmpfs_index < destination_dir_index < bind_index

@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only bubblewrap profile")
@pytest.mark.parametrize("cwd", [Path("/"), Path("/tmp")])
def test_bubblewrap_profile_rejects_unsafe_worker_directory(cwd):
    with pytest.raises(ProcessError, match="filesystem root or /tmp"):
        _bubblewrap_profile(
            Path("/usr/bin/bwrap"),
            executable=Path(sys.executable).resolve(),
            cwd=cwd,
        )

@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only Bubblewrap workspace")
def test_bubblewrap_workspace_is_unique_empty_and_cleaned(tmp_path, monkeypatch):
    worker = IsolatedWorker(
        allowed_modules={"tests"},
        workspace_parent=tmp_path,
        bubblewrap=True,
    )
    observed = []

    def fake_execute(
        callable_ref, *args, _worker_cwd=None,
        _worker_package_source=None, **kwargs
    ):
        assert _worker_cwd is not None and _worker_cwd.is_dir()
        assert _worker_package_source is not None
        assert _worker_package_source.is_dir()
        assert (_worker_package_source / "execution" / "worker.py").is_file()
        assert (_worker_package_source / "configs" / "development.yaml").is_file()
        assert list(_worker_cwd.iterdir()) == []
        observed.append(_worker_cwd)
        (_worker_cwd / "worker-output.txt").write_text("private")
        return 42

    monkeypatch.setattr(worker, "_execute_authorized_impl", fake_execute)

    assert worker._execute_authorized("tests:callback") == 42
    assert worker._execute_authorized("tests:callback") == 42

    assert len(observed) == 2
    assert observed[0] != observed[1]
    assert all(not path.exists() for path in observed)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only Bubblewrap workspace")
def test_bubblewrap_workspace_is_cleaned_after_authorization_failure(
    tmp_path, monkeypatch
):
    worker = IsolatedWorker(
        allowed_modules={"tests"},
        workspace_parent=tmp_path,
        bubblewrap=True,
    )
    observed = []

    def deny(
        callable_ref, *args, _worker_cwd=None,
        _worker_package_source=None, **kwargs
    ):
        observed.append((_worker_cwd, _worker_package_source))
        raise PermissionError("authorization denied")

    monkeypatch.setattr(worker, "_execute_authorized_impl", deny)

    with pytest.raises(PermissionError, match="authorization denied"):
        worker._execute_authorized("tests:callback")

    assert len(observed) == 1
    assert not observed[0][0].exists()
    assert not observed[0][1].exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only Bubblewrap workspace")
def test_bubblewrap_workspace_is_retained_when_termination_is_uncertain(
    tmp_path, monkeypatch
):
    worker = IsolatedWorker(
        allowed_modules={"tests"},
        workspace_parent=tmp_path,
        bubblewrap=True,
    )
    observed = []
    failure = ProcessError("worker termination failed")
    failure._sentinel_retain_workspace = True

    def fail(
        callable_ref, *args, _worker_cwd=None,
        _worker_package_source=None, **kwargs
    ):
        observed.append((_worker_cwd, _worker_package_source))
        raise failure

    monkeypatch.setattr(worker, "_execute_authorized_impl", fail)

    with pytest.raises(ProcessError, match="worker termination failed") as caught:
        worker._execute_authorized("tests:callback")

    assert caught.value is failure
    assert len(observed) == 1
    workspace, package_source = observed[0]
    retained_root = workspace.parent
    assert workspace.is_dir()
    assert package_source.is_dir()
    assert (package_source / "execution" / "worker.py").is_file()
    assert any(
        str(retained_root) in note
        for note in getattr(caught.value, "__notes__", [])
    )

    # Test-owned cleanup after verifying the production retention behavior.
    shutil.rmtree(retained_root)

@pytest.mark.skipif(sys.platform != "linux", reason="Linux workspace permissions")
def test_bubblewrap_rejects_group_or_world_writable_workspace_parent(
    tmp_path, monkeypatch
):
    from sentinel.execution.isolated_worker import IsolatedWorker

    parent = tmp_path / "shared-workspaces"
    parent.mkdir()
    parent.chmod(0o777)

    monkeypatch.setattr(
        "sentinel.execution.isolated_worker.shutil.which",
        lambda _: "/usr/bin/bwrap",
    )

    try:
        with pytest.raises(ValueError, match="group- or world-writable"):
            IsolatedWorker(
                allowed_modules=set(),
                workspace_parent=parent,
                bubblewrap=True,
            )
    finally:
        parent.chmod(0o700)


def test_process_only_worker_rejects_reserved_internal_workspace_argument(
    tmp_path,
):
    from sentinel.execution.isolated_worker import IsolatedWorker

    worker = IsolatedWorker(allowed_modules=set())

    with pytest.raises(TypeError, match="reserved for internal worker use"):
        worker._execute_authorized(
            "tests:callback",
            _worker_cwd=tmp_path,
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only Bubblewrap integration")
def test_bubblewrap_generated_profile_executes_worker_from_readonly_snapshot(
    tmp_path,
):
    from sentinel.execution.isolated_worker import _create_package_snapshot

    located = shutil.which("bwrap")
    if located is None:
        pytest.skip("Bubblewrap executable is unavailable.")

    bubblewrap = Path(located).resolve()
    executable = Path(sys.executable).resolve()
    package_source = _create_package_snapshot(tmp_path / "package")
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)

    host_repository = str(Path.cwd().resolve())

    profile = _bubblewrap_profile(
        bubblewrap,
        executable=executable,
        cwd=workspace.resolve(),
        package_source=package_source,
    )

    probe = r"""
import pathlib
import sys

sys.dont_write_bytecode = True

import sentinel
import sentinel.execution.worker

package_file = pathlib.Path(sentinel.__file__).resolve()
assert str(package_file) == "/opt/sentinel/__init__.py", package_file

worker_file = pathlib.Path(sentinel.execution.worker.__file__).resolve()
assert str(worker_file).startswith("/opt/sentinel/"), worker_file

workspace = pathlib.Path.cwd()
(workspace / "bubblewrap-integration-write.txt").write_text(
    "workspace writable", encoding="utf-8"
)

try:
    (package_file.parent / "must-not-write.txt").write_text(
        "this must fail", encoding="utf-8"
    )
except OSError:
    pass
else:
    raise AssertionError("Package snapshot unexpectedly allows writes")

host_repository = pathlib.Path(sys.argv[1])
assert not host_repository.exists(), (
    f"Host repository path is visible: {host_repository}"
)

print("SENTINEL_WORKER_IMPORT_OK")
print("PACKAGE_SOURCE_READ_ONLY_OK")
print("WORKSPACE_WRITE_OK")
print("HOST_REPOSITORY_HIDDEN_OK")
"""

    command = [
        *profile,
        "--",
        str(executable),
        "-c",
        probe,
        host_repository,
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    if result.returncode != 0:
        error = result.stderr.lower()
        namespace_errors = (
            "creating new namespace failed",
            "operation not permitted",
            "user namespaces are not available",
        )
        if any(marker in error for marker in namespace_errors):
            pytest.skip(
                "Bubblewrap namespace creation is unavailable: "
                + result.stderr.strip()
            )

        pytest.fail(
            "Generated Bubblewrap profile failed.\n"
            f"Return code: {result.returncode}\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )

    expected = (
        "SENTINEL_WORKER_IMPORT_OK",
        "PACKAGE_SOURCE_READ_ONLY_OK",
        "WORKSPACE_WRITE_OK",
        "HOST_REPOSITORY_HIDDEN_OK",
    )
    for marker in expected:
        assert marker in result.stdout, (
            f"Missing integration marker {marker!r}.\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )

    assert (workspace / "bubblewrap-integration-write.txt").read_text(
        encoding="utf-8"
    ) == "workspace writable"
    assert not (package_source / "must-not-write.txt").exists()

@pytest.mark.skipif(
    sys.platform != "linux",
    reason="Linux-only Bubblewrap configuration",
)
def test_bubblewrap_rejects_workspace_parent_inside_package(
    tmp_path, monkeypatch
):
    import sentinel.execution.isolated_worker as module

    package_root = tmp_path / "sentinel-package"
    package_root.mkdir()
    workspace_parent = package_root / "workspaces"
    workspace_parent.mkdir()

    fake_module = package_root / "execution" / "isolated_worker.py"
    monkeypatch.setattr(module, "__file__", str(fake_module))
    monkeypatch.setattr(module.shutil, "which", lambda _: "/usr/bin/bwrap")

    with pytest.raises(
        ValueError,
        match="workspace_parent must be outside the Sentinel package",
    ):
        IsolatedWorker(
            allowed_modules={"tests"},
            workspace_parent=workspace_parent,
            bubblewrap=True,
        )
