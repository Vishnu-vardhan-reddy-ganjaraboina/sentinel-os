from __future__ import annotations

from importlib.resources import files

from sentinel.cli.main import CLI


def test_start_parser_uses_packaged_configuration_by_default() -> None:
    args = CLI._build_parser().parse_args(["start"])

    assert args.config is None


def test_start_parser_preserves_explicit_configuration_path(tmp_path) -> None:
    config_path = tmp_path / "custom.yaml"

    args = CLI._build_parser().parse_args(
        ["start", "--config", str(config_path)]
    )

    assert args.config == config_path


def test_packaged_configuration_is_loaded_outside_source_tree(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    configuration = CLI._load_start_configuration(None)

    assert configuration.get("logging.level") == "INFO"
    assert configuration.get("kernel.max_services") == 100
    assert configuration.get("storage.backend") == "sqlite"


def test_explicit_configuration_path_is_loaded(tmp_path) -> None:
    resource = files("sentinel").joinpath(
        "configs",
        "development.yaml",
    )
    config_path = tmp_path / "custom.yaml"
    config_path.write_text(
        resource.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    configuration = CLI._load_start_configuration(config_path)

    assert configuration.get("logging.level") == "INFO"
    assert configuration.get("kernel.max_services") == 100
    assert configuration.get("storage.backend") == "sqlite"
