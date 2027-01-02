"""SQLite persistence for trusted plugin registration and revocation state."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sentinel.plugins.manifest import PluginManifest


@dataclass(frozen=True, slots=True)
class StoredPlugin:
    plugin_id: str
    version: str
    owner_id: str
    manifest_json: str
    state: str


class SQLitePluginStateStore:
    """Durable minimal plugin records; executable objects are never stored."""

    _STATES = frozenset(
        {
            "registered",
            "loaded",
            "enabled",
            "disabled",
            "transitioning_load",
            "transitioning_enable",
            "transitioning_disable",
            "transitioning_unload",
            "recovery_required",
            "invalid",
            "revoked",
        }
    )

    def __init__(self, database: str | Path) -> None:
        if not isinstance(database, (str, Path)):
            raise TypeError("database must be a path.")
        self._database = Path(database).expanduser().resolve()
        self._ensure_schema()

    @property
    def database(self) -> Path:
        return self._database

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._database, timeout=45.0)

    def _ensure_schema(self) -> None:
        self._database.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute("PRAGMA busy_timeout=45000")
            connection.executescript(
                "CREATE TABLE IF NOT EXISTS plugin_registry ("
                "plugin_id TEXT PRIMARY KEY, version TEXT NOT NULL, "
                "owner_id TEXT NOT NULL, manifest_json TEXT NOT NULL, "
                "state TEXT NOT NULL, updated_at TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS plugin_revocations ("
                "plugin_id TEXT NOT NULL, version TEXT NOT NULL, "
                "reason TEXT NOT NULL, revoked_at TEXT NOT NULL, "
                "PRIMARY KEY(plugin_id, version));"
            )

    @staticmethod
    def serialize_manifest(manifest: PluginManifest) -> str:
        return json.dumps(
            {
                "manifest_schema_version": manifest.schema_version,
                "trust_level_request": manifest.trust_level_request,
                "plugin_id": manifest.plugin_id,
                "name": manifest.name,
                "version": manifest.version,
                "hooks": dict(manifest.hooks),
                "required_permissions": list(manifest.required_permissions),
                "declared_operations": list(manifest.declared_operations),
                "runtime_requirements": list(manifest.runtime_requirements),
                "hook_hashes": dict(manifest.hook_hashes),
                "dependency_hashes": dict(manifest.dependency_hashes),
                "publisher_id": manifest.publisher_id,
                "key_id": manifest.key_id,
                "signature_algorithm": manifest.signature_algorithm,
                "signature": manifest.signature,
                "operations": {
                    operation_id: {
                        "version": declaration.version,
                        "callable_reference": declaration.callable_reference,
                        "source_sha256": declaration.source_sha256,
                        "input_schema": _json_value(declaration.input_schema),
                        "output_schema": _json_value(declaration.output_schema),
                    }
                    for operation_id, declaration in manifest.operations.items()
                },
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )

    def register(self, manifest: PluginManifest, owner_id: str) -> None:
        if not isinstance(manifest, PluginManifest):
            raise TypeError("manifest must be a PluginManifest.")
        if not isinstance(owner_id, str) or not owner_id:
            raise ValueError("owner_id must be a non-empty string.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            revoked = connection.execute(
                "SELECT 1 FROM plugin_revocations WHERE plugin_id=? AND version=?",
                (manifest.plugin_id, manifest.version),
            ).fetchone()
            if revoked is not None:
                raise PermissionError("Plugin trust has been revoked.")
            connection.execute(
                "INSERT INTO plugin_registry "
                "(plugin_id, version, owner_id, manifest_json, state, updated_at) "
                "VALUES (?, ?, ?, ?, 'registered', ?)",
                (
                    manifest.plugin_id,
                    manifest.version,
                    owner_id,
                    self.serialize_manifest(manifest),
                    _now(),
                ),
            )
            connection.commit()
        except sqlite3.IntegrityError as exc:
            connection.rollback()
            raise ValueError("Plugin ID is already durably registered.") from exc
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def update_state(self, plugin_id: str, version: str, state: str) -> None:
        if state not in self._STATES:
            raise ValueError("Invalid persisted plugin lifecycle state.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if state != "revoked":
                revoked = connection.execute(
                    "SELECT 1 FROM plugin_revocations "
                    "WHERE plugin_id=? AND version=?",
                    (plugin_id, version),
                ).fetchone()
                if revoked is not None:
                    raise PermissionError("Plugin trust has been revoked.")
            cursor = connection.execute(
                "UPDATE plugin_registry SET state=?, updated_at=? "
                "WHERE plugin_id=? AND version=?",
                (state, _now(), plugin_id, version),
            )
            if cursor.rowcount != 1:
                raise KeyError("Durable plugin registration was not found.")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def begin_transition(
        self,
        plugin_id: str,
        version: str,
        operation: str,
    ) -> None:
        """Claim one lifecycle transition with a durable compare-and-swap."""
        sources = {
            "load": ("registered",),
            "enable": ("loaded",),
            "disable": ("enabled",),
            "unload": ("loaded", "disabled"),
        }
        source_states = sources.get(operation)
        if source_states is None:
            raise ValueError("Invalid plugin lifecycle operation.")
        target_state = f"transitioning_{operation}"
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            revoked = connection.execute(
                "SELECT 1 FROM plugin_revocations WHERE plugin_id=? AND version=?",
                (plugin_id, version),
            ).fetchone()
            if revoked is not None:
                raise PermissionError("Plugin trust has been revoked.")
            cursor = connection.execute(
                "UPDATE plugin_registry SET state=?, updated_at=? "
                "WHERE plugin_id=? AND version=? AND state IN ("  # nosec B608: only placeholder punctuation is generated; every state value is passed as a bound parameter.
                + ",".join("?" for _ in source_states)
                + ")",
                (target_state, _now(), plugin_id, version, *source_states),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(
                    "Plugin lifecycle transition is stale or already in progress."
                )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def unregister(self, plugin_id: str, version: str) -> None:
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "DELETE FROM plugin_registry WHERE plugin_id=? AND version=?",
                (plugin_id, version),
            )
            if cursor.rowcount != 1:
                raise KeyError("Durable plugin registration was not found.")

    def records(self) -> tuple[StoredPlugin, ...]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT plugin_id, version, owner_id, manifest_json, state "
                "FROM plugin_registry ORDER BY plugin_id"
            ).fetchall()
        return tuple(
            StoredPlugin(
                str(row[0]),
                str(row[1]),
                str(row[2]),
                str(row[3]),
                str(row[4]),
            )
            for row in rows
        )

    def is_revoked(self, plugin_id: str, version: str) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM plugin_revocations WHERE plugin_id=? AND version=?",
                (plugin_id, version),
            ).fetchone()
        return row is not None

    def revoked_records(self) -> tuple[tuple[str, str], ...]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT plugin_id, version FROM plugin_revocations"
            ).fetchall()
        return tuple((str(row[0]), str(row[1])) for row in rows)

    def revoke(self, plugin_id: str, version: str, reason: str) -> None:
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
            raise ValueError("revocation reason must contain 1 to 512 characters.")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO plugin_revocations "
                "(plugin_id, version, reason, revoked_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(plugin_id, version) DO NOTHING",
                (plugin_id, version, reason.strip(), _now()),
            )
            cursor = connection.execute(
                "UPDATE plugin_registry SET state='revoked', updated_at=? "
                "WHERE plugin_id=? AND version=?",
                (_now(), plugin_id, version),
            )
            if cursor.rowcount != 1:
                raise KeyError("Durable plugin registration was not found.")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def execution_guard(
        self,
        plugin_id: str,
        version: str,
        *,
        require_enabled: bool = False,
        allow_unregistered: bool = False,
    ) -> Iterator[None]:
        """Check durable lifecycle state and revocation at one ordered point.

        The successful check commits before yielding. A disable or revocation
        ordered after this check applies to later admissions; already admitted
        work may finish.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT state FROM plugin_registry "
                "WHERE plugin_id=? AND version=?",
                (plugin_id, version),
            ).fetchone()
            revoked = connection.execute(
                "SELECT 1 FROM plugin_revocations WHERE plugin_id=? AND version=?",
                (plugin_id, version),
            ).fetchone()
            if revoked is not None:
                raise PermissionError("Plugin trust has been revoked.")
            if row is None:
                if not allow_unregistered or require_enabled:
                    raise PermissionError("Plugin is not durably registered.")
            else:
                state = row[0]
                if not isinstance(state, str) or state not in self._STATES:
                    raise PermissionError("Plugin durable state is invalid.")
                if state == "revoked":
                    raise PermissionError("Plugin trust has been revoked.")
                if require_enabled and state != "enabled":
                    raise PermissionError("Plugin is not durably enabled.")
            connection.commit()
            yield
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _json_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    return value
