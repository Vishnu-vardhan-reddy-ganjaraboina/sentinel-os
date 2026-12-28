from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from sentinel.cli import CLI
from sentinel.control.endpoint import (
    ControlEndpoint,
    ControlEndpointRegistry,
)
from sentinel.control_plane.commands import KernelCommand
from sentinel.control_plane.endpoint_registry import (
    ControlPlaneEndpoint,
    ControlPlaneEndpointRegistry,
)
from sentinel.control_plane.result import ControlResult


def test_help_parser() -> None:
    parser = CLI._build_parser()

    args = parser.parse_args(
        [
            "start",
            "--config",
            "custom.yaml",
            "--profile",
            "development",
        ]
    )

    assert args.command == "start"
    assert args.config == Path("custom.yaml")
    assert args.profile == "development"


def test_start_parser_does_not_assume_packaged_development_config() -> None:
    parser = CLI._build_parser()

    args = parser.parse_args(["start"])

    assert args.config is None


def test_start_passes_optional_configuration_to_start() -> None:
    cli = CLI()
    captured: dict[str, object] = {}

    def fake_start(
        *,
        config_path: Path | None,
        profile_name: str,
    ) -> int:
        captured["config_path"] = config_path
        captured["profile_name"] = profile_name
        return 0

    cli._start = fake_start  # type: ignore[method-assign]

    assert cli.run(["start"]) == 0
    assert captured == {
        "config_path": None,
        "profile_name": "default",
    }


def test_system_status_parser() -> None:
    parser = CLI._build_parser()

    args = parser.parse_args(
        [
            "system",
            "status",
        ]
    )

    assert args.command == "system"
    assert args.system_command == "status"
    assert args.config is None


def test_system_health_parser() -> None:
    parser = CLI._build_parser()

    args = parser.parse_args(
        [
            "system",
            "health",
        ]
    )

    assert args.command == "system"
    assert args.system_command == "health"


def test_service_list_parser() -> None:
    parser = CLI._build_parser()

    args = parser.parse_args(
        [
            "service",
            "list",
        ]
    )

    assert args.command == "service"
    assert args.service_command == "list"
    assert args.config is None


@pytest.mark.parametrize(
    "command",
    [
        "status",
        "start",
        "stop",
        "restart",
    ],
)
def test_service_command_parser(command: str) -> None:
    parser = CLI._build_parser()

    args = parser.parse_args(
        [
            "service",
            command,
            "execution",
        ]
    )

    assert args.command == "service"
    assert args.service_command == command
    assert args.name == "execution"


def test_status_without_process(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = CLI()

    result = cli.run(["status"])

    assert result == 0

    assert capsys.readouterr().out.strip() == (
        "Sentinel OS: stopped"
    )


def test_health_without_process(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = CLI()

    result = cli.run(["health"])

    assert result == 1

    assert capsys.readouterr().out == (
        "Sentinel OS: stopped\n"
        "Healthy: false\n"
    )


def test_process_property_starts_empty() -> None:
    cli = CLI()

    assert cli.process is None
    assert cli.boot is None


def test_kernel_control_property_uses_registry(
    tmp_path,
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )

    cli = CLI(
        kernel_endpoint_registry=registry,
    )

    assert cli.kernel_control.endpoint_registry is registry


def test_system_status_uses_kernel_control(
    tmp_path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )

    cli = CLI(
        kernel_endpoint_registry=registry,
    )

    captured = {}

    def fake_execute(command, data=None, **kwargs):
        captured["command"] = command
        captured["data"] = data

        return ControlResult(
            success=True,
            command=command.value,
            data={
                "running": True,
            },
        )

    monkeypatch.setattr(
        cli.kernel_control,
        "execute",
        fake_execute,
    )

    result = cli.run(
        [
            "system",
            "status",
        ]
    )

    assert result == 0
    assert captured["command"] is KernelCommand.SYSTEM_STATUS
    assert captured["data"] is None

    assert capsys.readouterr().out == (
        "running: True\n"
    )


def test_system_health_uses_kernel_control(
    tmp_path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )

    cli = CLI(
        kernel_endpoint_registry=registry,
    )

    captured = {}

    def fake_execute(command, data=None, **kwargs):
        captured["command"] = command
        captured["data"] = data

        return ControlResult(
            success=True,
            command=command.value,
            data={
                "healthy": True,
            },
        )

    monkeypatch.setattr(
        cli.kernel_control,
        "execute",
        fake_execute,
    )

    result = cli.run(
        [
            "system",
            "health",
        ]
    )

    assert result == 0
    assert captured["command"] is KernelCommand.SYSTEM_HEALTH
    assert captured["data"] is None

    assert capsys.readouterr().out == (
        "healthy: True\n"
    )


def test_service_list_uses_kernel_control(
    tmp_path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )

    cli = CLI(
        kernel_endpoint_registry=registry,
    )

    captured = {}

    def fake_execute(command, data=None, **kwargs):
        captured["command"] = command
        captured["data"] = data

        return ControlResult(
            success=True,
            command=command.value,
            data={
                "services": [
                    "execution",
                    "memory",
                ],
            },
        )

    monkeypatch.setattr(
        cli.kernel_control,
        "execute",
        fake_execute,
    )

    result = cli.run(
        [
            "service",
            "list",
        ]
    )

    assert result == 0
    assert captured["command"] is KernelCommand.SERVICE_LIST
    assert captured["data"] == {}

    assert capsys.readouterr().out == (
        "services: ['execution', 'memory']\n"
    )


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            "status",
            KernelCommand.SERVICE_STATUS,
        ),
        (
            "start",
            KernelCommand.SERVICE_START,
        ),
        (
            "stop",
            KernelCommand.SERVICE_STOP,
        ),
        (
            "restart",
            KernelCommand.SERVICE_RESTART,
        ),
    ],
)
def test_service_command_uses_kernel_control(
    command: str,
    expected: KernelCommand,
    tmp_path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )

    cli = CLI(
        kernel_endpoint_registry=registry,
    )

    captured = {}

    def fake_execute(kernel_command, data=None, **kwargs):
        captured["command"] = kernel_command
        captured["data"] = data

        return ControlResult(
            success=True,
            command=kernel_command.value,
            data={
                "name": "execution",
            },
        )

    monkeypatch.setattr(
        cli.kernel_control,
        "execute",
        fake_execute,
    )

    result = cli.run(
        [
            "service",
            command,
            "execution",
        ]
    )

    assert result == 0
    assert captured["command"] is expected
    assert captured["data"] == {
        "name": "execution",
    }

    assert capsys.readouterr().out == (
        "name: execution\n"
    )


def test_kernel_control_failure_returns_one(
    tmp_path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )

    cli = CLI(
        kernel_endpoint_registry=registry,
    )

    monkeypatch.setattr(
        cli.kernel_control,
        "execute",
        lambda command, data=None, **kwargs: ControlResult(
            success=False,
            command=command.value,
            error="Permission denied.",
        ),
    )

    result = cli.run(
        [
            "system",
            "health",
        ]
    )

    assert result == 1

    assert capsys.readouterr().out == (
        "Permission denied.\n"
    )


def test_kernel_control_connection_failure_returns_one(
    tmp_path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )

    cli = CLI(
        kernel_endpoint_registry=registry,
    )

    def fail_execute(command, data=None, **kwargs):
        raise RuntimeError(
            "connection failed"
        )

    monkeypatch.setattr(
        cli.kernel_control,
        "execute",
        fail_execute,
    )

    result = cli.run(
        [
            "system",
            "status",
        ]
    )

    assert result == 1

    assert capsys.readouterr().out == (
        "Unable to contact Kernel Control Plane: "
        "connection failed\n"
    )


def test_start_with_missing_configuration_returns_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = CLI()
    missing_config = tmp_path / "missing.yaml"

    result = cli.run(
        ["start", "--config", str(missing_config)]
    )

    assert result == 1
    assert "Sentinel OS start failed:" in capsys.readouterr().out


def test_status_uses_authenticated_kernel_control_when_process_endpoint_absent(
    tmp_path: Path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = ControlPlaneEndpointRegistry(tmp_path / "kernel-control.json")
    registry.publish(
        ControlPlaneEndpoint(version=1, host="127.0.0.1", port=43210)
    )
    cli = CLI(kernel_endpoint_registry=registry)
    captured = {}

    def fake_execute(command, data=None, **kwargs):
        captured["command"] = command
        return ControlResult(
            success=True,
            command=command.value,
            data={"running": True},
        )

    monkeypatch.setattr(cli.kernel_control, "execute", fake_execute)

    assert cli.run(["status"]) == 0
    assert captured["command"] is KernelCommand.SYSTEM_STATUS
    assert capsys.readouterr().out == "running: True\n"


def test_health_uses_authenticated_kernel_control_when_process_endpoint_absent(
    tmp_path: Path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = ControlPlaneEndpointRegistry(tmp_path / "kernel-control.json")
    registry.publish(
        ControlPlaneEndpoint(version=1, host="127.0.0.1", port=43210)
    )
    cli = CLI(kernel_endpoint_registry=registry)
    captured = {}

    def fake_execute(command, data=None, **kwargs):
        captured["command"] = command
        return ControlResult(
            success=True,
            command=command.value,
            data={"healthy": True},
        )

    monkeypatch.setattr(cli.kernel_control, "execute", fake_execute)

    assert cli.run(["health"]) == 0
    assert captured["command"] is KernelCommand.SYSTEM_HEALTH
    assert capsys.readouterr().out == "healthy: True\n"


def test_stop_refuses_legacy_remote_shutdown_when_kernel_endpoint_exists(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry = ControlPlaneEndpointRegistry(tmp_path / "kernel-control.json")
    registry.publish(
        ControlPlaneEndpoint(version=1, host="127.0.0.1", port=43210)
    )
    cli = CLI(kernel_endpoint_registry=registry)

    assert cli.run(["stop"]) == 1
    assert capsys.readouterr().out == (
        "Remote process shutdown is disabled for this deployment. "
        "Use Ctrl+C in the foreground Sentinel console.\n"
    )


@pytest.mark.parametrize(
    ("runtime_environment", "expected_enabled"),
    [("production", False), ("PRODUCTION", False), ("development", True)],
)
def test_cli_selects_process_control_server_by_runtime_environment(
    runtime_environment: str,
    expected_enabled: bool,
    tmp_path: Path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_module = importlib.import_module("sentinel.cli.main")

    class FakeConfiguration:
        configuration = None

        def __init__(self) -> None:
            self.configuration = self

        def load(self, _path) -> None:
            return None

        def get(self, key: str, default=None):
            values = {
                "logging.file": "logs/sentinel.log",
                "logging.level": "INFO",
                "runtime.environment": runtime_environment,
                "control_plane.authentication.enabled": False,
            }
            return values.get(key, default)

    captured = {}

    class FakeProcessHost:
        def __init__(
            self,
            _boot_manager,
            *,
            endpoint_registry,
            enable_control_server=True,
        ) -> None:
            captured["enable_control_server"] = enable_control_server
            self.running = False

        def start(self):
            self.running = True
            return SimpleNamespace(message="started")

        def wait(self):
            return True

        def stop(self):
            self.running = False
            return SimpleNamespace(message="stopped")

    monkeypatch.setattr(cli_module, "BootConfiguration", FakeConfiguration)
    monkeypatch.setattr(
        cli_module.BootManager,
        "from_configuration",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(cli_module, "ProcessHost", FakeProcessHost)
    monkeypatch.setattr(cli_module, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(cli_module, "shutdown_logging", lambda: None)

    cli = CLI(
        endpoint_registry=ControlEndpointRegistry(
            tmp_path / "control.json"
        ),
    )

    assert cli._start(Path("unused.yaml"), "default") == 0
    assert captured["enable_control_server"] is expected_enabled
    output = capsys.readouterr().out
    if runtime_environment.strip().lower() == "production":
        assert "unauthenticated process control is disabled" in output


@pytest.mark.parametrize(
    "runtime_environment",
    [None, "", "test", "staging"],
)
def test_cli_rejects_missing_or_unsupported_runtime_environment(
    runtime_environment: str | None,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeConfiguration:
        def get(self, key: str, default=None):
            if key == "runtime.environment":
                return runtime_environment
            if key == "logging.file":
                return "logs/sentinel.log"
            if key == "logging.level":
                return "INFO"
            return default

    cli = CLI()

    monkeypatch.setattr(
        cli,
        "_load_start_configuration",
        lambda _path: FakeConfiguration(),
    )

    assert cli._start(Path("unused.yaml"), "default") == 1
    assert "runtime.environment" in capsys.readouterr().out

def test_remote_running_uses_kernel_status_when_legacy_endpoint_absent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    registry = ControlPlaneEndpointRegistry(tmp_path / "kernel-control.json")
    registry.publish(
        ControlPlaneEndpoint(version=1, host="127.0.0.1", port=43210)
    )
    cli = CLI(kernel_endpoint_registry=registry)
    captured = {}

    def fake_execute(command, data=None, **kwargs):
        captured["command"] = command
        return ControlResult(
            success=True,
            command=command.value,
            data={"services": [], "service_count": 0},
        )

    monkeypatch.setattr(cli.kernel_control, "execute", fake_execute)

    assert cli._remote_is_running() is True
    assert captured["command"] is KernelCommand.SYSTEM_STATUS


def test_kernel_remote_is_running_returns_false_without_registered_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )
    cli = CLI(kernel_endpoint_registry=registry)

    def unexpected_execute(*args, **kwargs):
        raise AssertionError("No endpoint is registered; execute must not run.")

    monkeypatch.setattr(cli.kernel_control, "execute", unexpected_execute)

    assert cli._kernel_remote_is_running() is False


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("authentication failed"),
        OSError("connection refused"),
    ],
    ids=["authentication-failure", "connection-failure"],
)
def test_kernel_remote_is_running_fails_closed_on_control_error(
    failure: Exception,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )
    registry.publish(
        ControlPlaneEndpoint(version=1, host="127.0.0.1", port=43210)
    )
    cli = CLI(kernel_endpoint_registry=registry)

    def fail_execute(*args, **kwargs):
        raise failure

    monkeypatch.setattr(cli.kernel_control, "execute", fail_execute)

    with pytest.raises(
        RuntimeError,
        match="refusing to start another instance",
    ):
        cli._kernel_remote_is_running()


@pytest.mark.parametrize(
    "response",
    [
        ControlResult(
            success=False,
            command=KernelCommand.SYSTEM_STATUS.value,
            error="Authentication failed",
            data={},
        ),
        ControlResult(
            success=True,
            command=KernelCommand.SYSTEM_STATUS.value,
            data={"services": "invalid", "service_count": 0},
        ),
    ],
    ids=["rejected-status", "invalid-status-payload"],
)
def test_kernel_remote_is_running_fails_closed_on_invalid_status(
    response: ControlResult,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )
    registry.publish(
        ControlPlaneEndpoint(version=1, host="127.0.0.1", port=43210)
    )
    cli = CLI(kernel_endpoint_registry=registry)

    monkeypatch.setattr(
        cli.kernel_control,
        "execute",
        lambda *args, **kwargs: response,
    )

    with pytest.raises(
        RuntimeError,
        match="refusing to start another instance",
    ):
        cli._kernel_remote_is_running()

def test_remote_running_falls_back_to_kernel_status_after_stale_process_endpoint(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import socket

    process_registry = ControlEndpointRegistry(tmp_path / "control.json")

    # Reserve an ephemeral port, then release it so the registry is stale.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
        reservation.bind(("127.0.0.1", 0))
        stale_port = reservation.getsockname()[1]

    process_registry.save(
        ControlEndpoint(host="127.0.0.1", port=stale_port)
    )
    kernel_registry = ControlPlaneEndpointRegistry(
        tmp_path / "kernel-control.json"
    )
    kernel_registry.publish(
        ControlPlaneEndpoint(version=1, host="127.0.0.1", port=43210)
    )
    cli = CLI(
        endpoint_registry=process_registry,
        kernel_endpoint_registry=kernel_registry,
    )
    cli._remote_runtime_environment = "development"
    captured = {}

    def fake_execute(command, data=None, **kwargs):
        captured["command"] = command
        return ControlResult(
            success=True,
            command=command.value,
            data={"services": [], "service_count": 0},
        )

    monkeypatch.setattr(cli.kernel_control, "execute", fake_execute)

    assert cli._remote_is_running() is True
    assert process_registry.exists() is False
    assert captured["command"] is KernelCommand.SYSTEM_STATUS


def test_production_status_never_contacts_legacy_process_endpoint(
    tmp_path: Path,
    monkeypatch,
) -> None:
    process_registry = ControlEndpointRegistry(tmp_path / "control.json")
    process_registry.save(ControlEndpoint(host="127.0.0.1", port=43211))
    kernel_registry = ControlPlaneEndpointRegistry(tmp_path / "kernel-control.json")
    kernel_registry.publish(
        ControlPlaneEndpoint(version=1, host="127.0.0.1", port=43210)
    )
    cli = CLI(
        endpoint_registry=process_registry,
        kernel_endpoint_registry=kernel_registry,
    )
    cli._remote_runtime_environment = "production"

    def forbidden_legacy_client():
        raise AssertionError("production must not create a legacy client")

    monkeypatch.setattr(cli, "_remote_client", forbidden_legacy_client)
    monkeypatch.setattr(cli, "_kernel_system_command", lambda command: 0)

    assert cli._status() == 0


def test_production_stop_never_contacts_legacy_process_endpoint(
    tmp_path: Path,
    monkeypatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    process_registry = ControlEndpointRegistry(tmp_path / "control.json")
    process_registry.save(ControlEndpoint(host="127.0.0.1", port=43211))
    kernel_registry = ControlPlaneEndpointRegistry(tmp_path / "kernel-control.json")
    kernel_registry.publish(
        ControlPlaneEndpoint(version=1, host="127.0.0.1", port=43210)
    )
    cli = CLI(
        endpoint_registry=process_registry,
        kernel_endpoint_registry=kernel_registry,
    )
    cli._remote_runtime_environment = "production"

    def forbidden_legacy_client():
        raise AssertionError("production must not create a legacy client")

    monkeypatch.setattr(cli, "_remote_client", forbidden_legacy_client)

    assert cli._stop() == 1
    assert "Remote process shutdown is disabled" in capsys.readouterr().out


def _write_runtime_config(path: Path, environment: str) -> Path:
    path.write_text(
        f"runtime:\n  environment: {environment}\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    "relative_path",
    ["configs/development.yaml", "sentinel/configs/development.yaml"],
)
def test_bundled_development_configs_select_development_mode(
    relative_path: str,
) -> None:
    config_path = Path(__file__).resolve().parents[1] / relative_path
    cli = CLI()

    environment = cli._load_remote_environment(config_path)
    cli._remote_runtime_environment = environment

    assert environment == "development"
    assert cli._remote_requires_secure_control is False

@pytest.mark.parametrize(
    ("argv", "expected_secure"),
    [
        (["system", "status"], True),
        (["system", "status", "--config", "{config}"], False),
        (["service", "list"], True),
        (["service", "list", "--config", "{config}"], False),
    ],
)
def test_system_and_service_commands_select_security_mode(
    argv: list[str],
    expected_secure: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _write_runtime_config(tmp_path / "development.yaml", "development")
    actual_argv = [str(config) if item == "{config}" else item for item in argv]
    cli = CLI()
    captured: dict[str, object] = {}

    def fake_execute(command, data=None, **kwargs):
        captured["require_secure"] = kwargs.get("require_secure", False)
        return ControlResult(
            success=True,
            command=command.value,
            data={"ok": True},
        )

    monkeypatch.setattr(cli.kernel_control, "execute", fake_execute)
    assert cli.run(actual_argv) == 0
    assert captured["require_secure"] is expected_secure


def test_system_command_accepts_production_config_and_requires_secure_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _write_runtime_config(tmp_path / "production.yaml", "production")
    cli = CLI()
    captured: dict[str, object] = {}

    def fake_execute(command, data=None, **kwargs):
        captured["require_secure"] = kwargs.get("require_secure", False)
        return ControlResult(success=True, command=command.value, data={"ok": True})

    monkeypatch.setattr(cli.kernel_control, "execute", fake_execute)
    assert cli.run(["system", "health", "--config", str(config)]) == 0
    assert captured["require_secure"] is True


def test_invalid_system_config_fails_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "invalid.yaml"
    config.write_text("runtime:\n  environment: staging\n", encoding="utf-8")
    cli = CLI()
    assert cli.run(["system", "status", "--config", str(config)]) == 2
    assert "Unsupported runtime.environment" in capsys.readouterr().out
