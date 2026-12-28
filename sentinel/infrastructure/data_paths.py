"""Resolve persistent database paths for production deployments."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

from sentinel.infrastructure.configuration import Configuration


class ProductionDataPathError(ValueError):
    """Raised when a production data path is unsafe or ambiguous."""


def require_explicit_production_environment(
    configuration: Configuration | None,
) -> None:
    """Require an explicit production environment for production composition."""
    if configuration is None:
        raise ProductionDataPathError(
            "Production composition requires an explicit runtime.environment."
        )
    environment = configuration.get("runtime.environment")
    if not isinstance(environment, str) or environment.strip().lower() != "production":
        raise ProductionDataPathError(
            "Production composition requires runtime.environment: production."
        )


def is_production_configuration(configuration: Configuration | None) -> bool:
    """Return whether configuration explicitly selects the production environment."""
    if configuration is None:
        return False
    environment = configuration.get("runtime.environment", "development")
    if not isinstance(environment, str) or not environment.strip():
        raise ProductionDataPathError("runtime.environment must be a non-empty string.")
    return environment.strip().lower() == "production"


def production_data_root(
    configuration: Configuration,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Return the configured or platform-default production data directory.

    Precedence: runtime.data_directory, SENTINEL_DATA_DIR, OS default.
    Configured roots and environment overrides must be absolute paths.
    """
    environment = os.environ if environ is None else environ
    configured_root = configuration.get("runtime.data_directory")
    environment_root = environment.get("SENTINEL_DATA_DIR")

    if configured_root is not None:
        root_value = configured_root
        source = "runtime.data_directory"
    elif environment_root:
        root_value = environment_root
        source = "SENTINEL_DATA_DIR"
    else:
        if sys.platform == "win32":
            local_app_data = environment.get("LOCALAPPDATA")
            if not local_app_data:
                raise ProductionDataPathError(
                    "LOCALAPPDATA is required to determine the Windows "
                    "production data directory."
                )
            root = Path(local_app_data) / "Sentinel" / "data"
        elif sys.platform == "darwin":
            root = (
                Path.home()
                / "Library"
                / "Application Support"
                / "Sentinel"
                / "data"
            )
        else:
            xdg_data_home = environment.get("XDG_DATA_HOME")
            base = (
                Path(xdg_data_home)
                if xdg_data_home
                else Path.home() / ".local" / "share"
            )
            root = base / "sentinel" / "data"
        if not root.is_absolute():
            raise ProductionDataPathError(
                "The platform production data directory must be absolute."
            )
        return root

    if not isinstance(root_value, (str, Path)) or not str(root_value).strip():
        raise ProductionDataPathError(f"{source} must be a non-empty absolute path.")
    root = Path(root_value).expanduser()
    if not root.is_absolute():
        raise ProductionDataPathError(f"{source} must be an absolute path.")
    return root


def resolve_database_path(
    configuration: Configuration | None,
    key: str,
    default: str | Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve one configured database path without migrating existing data.

    Development/test configurations retain their existing path semantics.
    In production, absolute per-store paths win; relative paths are rooted in
    the production data directory. A pre-existing legacy CWD-relative database
    causes a fail-closed error rather than silently opening a new empty DB.
    """
    raw_value = default if configuration is None else configuration.get(key, default)
    if not isinstance(raw_value, (str, Path)) or not str(raw_value).strip():
        raise ProductionDataPathError(f"{key} must be a non-empty path.")
    configured_path = Path(raw_value).expanduser()

    if configuration is None or not is_production_configuration(configuration):
        return configured_path
    if configured_path.is_absolute():
        return configured_path

    if ".." in configured_path.parts:
        raise ProductionDataPathError(
            f"{key} cannot escape the production data directory."
        )

    relative_path = configured_path
    if relative_path.parts and relative_path.parts[0].lower() == "data":
        relative_path = Path(*relative_path.parts[1:])
    if not relative_path.parts:
        raise ProductionDataPathError(f"{key} must identify a database file.")

    root = production_data_root(configuration, environ=environ)
    target = root / relative_path
    try:
        resolved_root = root.resolve()
        resolved_target = target.resolve()
    except (OSError, RuntimeError) as exc:
        raise ProductionDataPathError(
            f"{key} cannot be resolved safely inside the production data directory."
        ) from exc

    if not resolved_target.is_relative_to(resolved_root):
        raise ProductionDataPathError(

    f"{key} resolves outside the production data directory "
    "through a symbolic link."

        )

    legacy = Path.cwd() / configured_path
    try:
        legacy_exists = legacy.exists()
        resolved_legacy = legacy.resolve() if legacy_exists else None
    except (OSError, RuntimeError) as exc:
        raise ProductionDataPathError(
            f"The legacy database path for {key} cannot be resolved safely."
        ) from exc
    if legacy_exists and resolved_legacy != resolved_target:
        raise ProductionDataPathError(
            "A legacy production database exists at "
            f"'{legacy}'. Sentinel will not create or open a new database at "
            f"'{resolved_target}' until the existing data is deliberately migrated or "
            "the database path is explicitly configured. No data was changed."
        )

    return resolved_target
