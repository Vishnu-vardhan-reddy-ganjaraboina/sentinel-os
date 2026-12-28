from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from sentinel.infrastructure.configuration import Configuration
from sentinel.infrastructure.data_paths import (
    ProductionDataPathError,
    production_data_root,
    require_explicit_production_environment,
    resolve_database_path,
)


def _production_config(**values: object) -> Configuration:
    return Configuration.from_dict(
        {
            "runtime": {"environment": "production", **values},
        }
    )


def test_development_database_path_is_unchanged_even_with_data_dir_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_DATA_DIR", "/tmp/sentinel-override")
    configuration = Configuration.from_dict(
        {"runtime": {"environment": "development"}}
    )

    assert resolve_database_path(
        configuration,
        "storage.database",
        "data/sentinel.db",
    ) == Path("data/sentinel.db")


def test_configured_production_data_directory_precedes_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    configured = tmp_path / "configured"
    environment = tmp_path / "environment"
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(environment))
    configuration = _production_config(data_directory=str(configured))

    assert production_data_root(configuration) == configured
    assert resolve_database_path(
        configuration,
        "storage.database",
        "data/sentinel.db",
    ) == configured / "sentinel.db"


def test_environment_data_directory_is_used_when_config_has_no_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "sentinel-data"
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(root))
    configuration = _production_config()

    assert resolve_database_path(
        configuration,
        "knowledge.database_path",
        "data/sentinel-knowledge.db",
    ) == root / "sentinel-knowledge.db"


def test_absolute_database_path_is_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(tmp_path / "root"))
    explicit = tmp_path / "explicit" / "database.sqlite3"
    configuration = _production_config()

    assert resolve_database_path(
        configuration,
        "storage.database",
        explicit,
    ) == explicit


def test_relative_custom_database_subdirectory_is_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(root))
    configuration = _production_config()

    assert resolve_database_path(
        configuration,
        "storage.database",
        "archive/tenant/main.sqlite3",
    ) == root / "archive" / "tenant" / "main.sqlite3"


def test_existing_legacy_database_fails_closed_without_migration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(tmp_path / "app-data"))
    legacy = tmp_path / "data" / "sentinel.db"
    legacy.parent.mkdir()
    legacy.write_bytes(b"existing database placeholder")
    configuration = _production_config()

    with pytest.raises(ProductionDataPathError, match="legacy production database"):
        resolve_database_path(
            configuration,
            "storage.database",
            "data/sentinel.db",
        )

    assert legacy.read_bytes() == b"existing database placeholder"
    assert not (tmp_path / "app-data" / "sentinel.db").exists()


def test_relative_data_root_is_rejected(tmp_path: Path) -> None:
    configuration = _production_config(data_directory="relative/data")

    with pytest.raises(ProductionDataPathError, match="absolute path"):
        production_data_root(configuration, environ={})


def test_runtime_composer_resolves_sqlite_storage_and_knowledge_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    from sentinel.runtime import RuntimeComposer

    root = tmp_path / "production-data"
    configuration = Configuration.from_dict(
        {
            "runtime": {
                "environment": "production",
                "data_directory": str(root),
            },
            "storage": {
                "backend": "sqlite",
                "database": "data/sentinel.db",
            },
            "knowledge": {
                "backend": "sqlite",
                "database_path": "data/sentinel-knowledge.db",
            },
            "memory": {
                "backend": "encrypted_sqlite",
                "database_path": "data/sentinel-memory.sqlite3",
            },
        }
    )
    import sys
    from types import SimpleNamespace

    from cryptography.fernet import Fernet
    monkeypatch.setitem(
        sys.modules,
        "keyring",
        SimpleNamespace(
            get_password=lambda service, username: Fernet.generate_key().decode(
                "ascii"
            ),
            get_keyring=lambda: SimpleNamespace(priority=1),
        ),
    )

    runtime = RuntimeComposer(configuration=configuration).compose()
    try:
        assert runtime.storage._database == root / "sentinel.db"

        with (
            patch("sentinel.runtime.SQLiteBackend") as backend_factory,
            patch(
                "sentinel.runtime.PersistentVectorStore",
                side_effect=lambda backend: backend,
            ),
        ):
            RuntimeComposer._create_knowledge_vector_store(configuration)

        backend_factory.assert_called_once_with(root / "sentinel-knowledge.db")
    finally:
        for service in reversed(runtime.services):
            if service.name in {"memory", "knowledge"}:
                service.shutdown()


def test_relative_xdg_data_home_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sentinel.infrastructure.data_paths.sys.platform", "linux")
    configuration = _production_config()

    with pytest.raises(ProductionDataPathError, match="must be absolute"):
        production_data_root(configuration, environ={"XDG_DATA_HOME": "relative"})


def test_relative_database_path_cannot_escape_data_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(tmp_path / "root"))
    configuration = _production_config()

    with pytest.raises(ProductionDataPathError, match="cannot escape"):
        resolve_database_path(
            configuration,
            "storage.database",
            "../outside.sqlite3",
        )


def test_database_path_rejects_symlinked_directory_outside_data_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "production-data"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        (root / "linked").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")
    configuration = _production_config(data_directory=str(root))

    with pytest.raises(ProductionDataPathError, match="symbolic link"):
        resolve_database_path(
            configuration,
            "storage.database",
            "linked/sentinel.db",
        )


def test_database_path_rejects_symlinked_database_file_outside_data_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "production-data"
    outside = tmp_path / "outside.sqlite3"
    root.mkdir()
    outside.write_bytes(b"outside database")
    try:
        (root / "sentinel.db").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")
    configuration = _production_config(data_directory=str(root))

    with pytest.raises(ProductionDataPathError, match="symbolic link"):
        resolve_database_path(
            configuration,
            "storage.database",
            "sentinel.db",
        )

    assert outside.read_bytes() == b"outside database"


def test_database_path_allows_symlink_resolving_inside_data_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "production-data"
    (root / "actual").mkdir(parents=True)
    try:
        (root / "linked").symlink_to(root / "actual", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")
    configuration = _production_config(data_directory=str(root))

    assert resolve_database_path(
        configuration,
        "storage.database",
        "linked/sentinel.db",
    ) == (root / "actual" / "sentinel.db").resolve()


def test_production_composition_requires_explicit_production_environment() -> None:
    with pytest.raises(
        ProductionDataPathError, match="runtime.environment: production"
    ):
        require_explicit_production_environment(Configuration.from_dict({}))
    require_explicit_production_environment(
        Configuration.from_dict({"runtime": {"environment": "production"}})
    )
