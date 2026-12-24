"""Verified migration of legacy workflow/scheduler tables out of action audit DB.

The copy and verify operations never modify the source database. Source table
removal is a separate, explicitly confirmed operation that first creates and
verifies a complete SQLite backup.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import stat
import sys
from collections.abc import Sequence
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

WORKFLOW_DDL: dict[str, str] = {
    "secure_workflows": (
        "CREATE TABLE secure_workflows ("
        "workflow_id TEXT NOT NULL, version TEXT NOT NULL, "
        "owner_id TEXT NOT NULL, fingerprint TEXT NOT NULL, "
        "updated_at TEXT NOT NULL, PRIMARY KEY(workflow_id, version))"
    ),
    "workflow_runs": (
        "CREATE TABLE workflow_runs ("
        "run_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, "
        "version TEXT NOT NULL, owner_id TEXT NOT NULL, "
        "status TEXT NOT NULL, completed_steps INTEGER NOT NULL, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, task_id TEXT)"
    ),
    "workflow_history": (
        "CREATE TABLE workflow_history ("
        "sequence INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, "
        "owner_id TEXT NOT NULL, operation TEXT NOT NULL, resource TEXT, "
        "fingerprint TEXT NOT NULL, created_at TEXT NOT NULL)"
    ),
}
SCHEDULER_DDL: dict[str, str] = {
    "secure_schedules": (
        "CREATE TABLE secure_schedules ("
        "schedule_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, "
        "workflow_version TEXT NOT NULL, workflow_fingerprint TEXT NOT NULL, "
        "owner_id TEXT NOT NULL, interval_seconds REAL NOT NULL, "
        "next_run_at TEXT NOT NULL, expires_at TEXT, status TEXT NOT NULL)"
    ),
    "scheduled_occurrences": (
        "CREATE TABLE scheduled_occurrences ("
        "occurrence_id TEXT PRIMARY KEY, schedule_id TEXT NOT NULL, "
        "due_at TEXT NOT NULL, status TEXT NOT NULL, run_id TEXT)"
    ),
}
GROUPS: dict[str, dict[str, str]] = {
    "workflow": WORKFLOW_DDL,
    "scheduler": SCHEDULER_DDL,
}
ALL_OPERATIONAL_TABLES = frozenset((*WORKFLOW_DDL, *SCHEDULER_DDL))


class MigrationError(RuntimeError):
    """Raised when migration preconditions or verification fail."""


def _database_path(value: str | Path, *, must_exist: bool = False) -> Path:
    path = Path(value).expanduser()
    try:
        info = path.lstat()
    except FileNotFoundError:
        if must_exist:
            raise MigrationError(f"database does not exist: {path}") from None
    else:
        attributes = getattr(info, "st_file_attributes", 0)
        reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if path.is_symlink() or attributes & reparse_point:
            raise MigrationError(
                f"database path must not be a symlink/reparse point: {path}"
            )
        if not path.is_file():
            raise MigrationError(f"database path is not a regular file: {path}")
    return path.resolve()


def _ensure_distinct_paths(paths: Sequence[Path]) -> None:
    for index, left in enumerate(paths):
        for right in paths[index + 1 :]:
            if left == right:
                raise MigrationError(
                    "source, backup, workflow, and scheduler paths must be distinct"
                )
            if left.exists() and right.exists() and os.path.samefile(left, right):
                raise MigrationError(
                    "database paths must not refer to the same underlying file"
                )


def _connect_read_only(path: Path) -> sqlite3.Connection:
    uri = path.as_uri() + "?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True, timeout=10)
    except sqlite3.Error as exc:
        raise MigrationError(f"could not open database read-only: {path}") from exc


# SQLite identifiers cannot be bound as query parameters. All dynamic
# identifiers are escaped through this helper; row values remain bound.
def _quote_identifier(value: str) -> str:
    """Quote an SQLite identifier and escape embedded double quotes."""
    return '"' + value.replace('"', '""') + '"'


def _user_tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND substr(name, 1, 7) != 'sqlite_'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _schema_objects(connection: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE substr(name, 1, 7) != 'sqlite_' ORDER BY type, name"
    ).fetchall()


def _table_sql(connection: sqlite3.Connection, table: str) -> str:
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if row is None or not isinstance(row[0], str):
        raise MigrationError(
            f"required table is missing or has no SQL definition: {table}"
        )
    return " ".join(row[0].split()).casefold()


def _validate_table(connection: sqlite3.Connection, table: str, ddl: str) -> None:
    actual_sql = _table_sql(connection, table)
    expected_sql = " ".join(ddl.split()).casefold()
    if actual_sql != expected_sql:
        raise MigrationError(
            f"table schema does not exactly match the supported legacy schema: {table}"
        )
    custom_indexes = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? "
        "AND sql IS NOT NULL",
        (table,),
    ).fetchall()
    if custom_indexes:
        names = ", ".join(str(row[0]) for row in custom_indexes)
        raise MigrationError(f"unsupported custom indexes on {table}: {names}")
    triggers = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
        (table,),
    ).fetchall()
    if triggers:
        names = ", ".join(str(row[0]) for row in triggers)
        raise MigrationError(f"unsupported triggers on {table}: {names}")


def _inspect_source(connection: sqlite3.Connection) -> dict[str, tuple[str, ...]]:
    present = _user_tables(connection) & ALL_OPERATIONAL_TABLES
    result: dict[str, tuple[str, ...]] = {}
    for group_name, ddl_by_table in GROUPS.items():
        group_present = present & ddl_by_table.keys()
        if group_present and group_present != ddl_by_table.keys():
            missing = sorted(ddl_by_table.keys() - group_present)
            raise MigrationError(
                "legacy "
                f"{group_name} table group is incomplete; missing: {', '.join(missing)}"
            )
        if group_present:
            for table, ddl in ddl_by_table.items():
                _validate_table(connection, table, ddl)
            result[group_name] = tuple(ddl_by_table)
    if not result:
        raise MigrationError("no legacy workflow or scheduler tables were found")
    return result


def _primary_key_order(connection: sqlite3.Connection, table: str) -> list[str]:
    rows = connection.execute(
        f"PRAGMA table_info({_quote_identifier(table)})"
    ).fetchall()
    return [
        str(row[1])
        for row in sorted(rows, key=lambda row: int(row[5]))
        if row[5]
    ]


def _rows(connection: sqlite3.Connection, table: str) -> list[tuple[Any, ...]]:
    order = _primary_key_order(connection, table)
    if not order:
        raise MigrationError(f"table has no declared primary key: {table}")
    quoted = ", ".join(_quote_identifier(column) for column in order)
    return connection.execute(
        f"SELECT * FROM {_quote_identifier(table)} ORDER BY {quoted}"  # nosec B608
    ).fetchall()


def _all_rows(connection: sqlite3.Connection, table: str) -> list[tuple[Any, ...]]:
    order = _primary_key_order(connection, table)
    if order:
        quoted = ", ".join(_quote_identifier(column) for column in order)
        return connection.execute(
            f"SELECT * FROM {_quote_identifier(table)} ORDER BY {quoted}"  # nosec B608
        ).fetchall()
    return connection.execute(
        f"SELECT * FROM {_quote_identifier(table)} ORDER BY rowid"  # nosec B608
    ).fetchall()


def _sequence_rows(connection: sqlite3.Connection) -> list[tuple[Any, ...]]:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
    ).fetchone()
    if exists is None:
        return []
    return connection.execute(
        "SELECT name, seq FROM sqlite_sequence ORDER BY name"
    ).fetchall()


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [
        str(row[1])
        for row in connection.execute(
            f"PRAGMA table_info({_quote_identifier(table)})"
        )
    ]


def _history_sequence(connection: sqlite3.Connection) -> int | None:
    row = connection.execute(
        "SELECT seq FROM sqlite_sequence WHERE name='workflow_history'"
    ).fetchone()
    return None if row is None else int(row[0])


def _set_history_sequence(
    connection: sqlite3.Connection, sequence: int | None
) -> None:
    if sequence is None:
        return
    max_row = connection.execute(
        "SELECT COALESCE(MAX(sequence), 0) FROM workflow_history"
    ).fetchone()
    target = max(sequence, int(max_row[0]))
    existing = connection.execute(
        "SELECT 1 FROM sqlite_sequence WHERE name='workflow_history'"
    ).fetchone()
    if existing is None:
        connection.execute(
            "INSERT INTO sqlite_sequence(name, seq) VALUES ('workflow_history', ?)",
            (target,),
        )
    else:
        connection.execute(
            "UPDATE sqlite_sequence SET seq=? WHERE name='workflow_history'",
            (target,),
        )


def _verify_group(
    source: sqlite3.Connection,
    destination: sqlite3.Connection,
    group_name: str,
) -> None:
    ddl_by_table = GROUPS[group_name]
    tables = _user_tables(destination)
    objects = _schema_objects(destination)
    if tables != set(ddl_by_table) or len(objects) != len(ddl_by_table) or any(
        row[0] != "table" for row in objects
    ):
        unexpected = ", ".join(sorted(tables ^ set(ddl_by_table)))
        if not unexpected:
            unexpected = "non-table object or schema mismatch"
        raise MigrationError(
            f"{group_name} destination contains unexpected or missing "
            f"schema objects: {unexpected}"
        )
    for table, ddl in ddl_by_table.items():
        _validate_table(destination, table, ddl)
        if _rows(source, table) != _rows(destination, table):
            raise MigrationError(f"row verification failed for {table}")
    if group_name == "workflow":
        if _history_sequence(source) != _history_sequence(destination):
            raise MigrationError("workflow_history AUTOINCREMENT state does not match")


def inspect(source_path: str | Path) -> dict[str, int]:
    """Inspect and validate supported source tables without modifying the DB."""
    source = _database_path(source_path, must_exist=True)
    with closing(_connect_read_only(source)) as connection:
        connection.execute("BEGIN")
        groups = _inspect_source(connection)
        return {
            table: len(_rows(connection, table))
            for tables in groups.values()
            for table in tables
        }


def copy(
    source_path: str | Path,
    workflow_path: str | Path,
    scheduler_path: str | Path,
) -> dict[str, str]:
    """Copy supported groups to separate DBs; source is always read-only."""
    source = _database_path(source_path, must_exist=True)
    destinations = {
        "workflow": _database_path(workflow_path),
        "scheduler": _database_path(scheduler_path),
    }
    _ensure_distinct_paths(
        [source, destinations["workflow"], destinations["scheduler"]]
    )
    with closing(_connect_read_only(source)) as source_connection:
        source_connection.execute("BEGIN")
        groups = _inspect_source(source_connection)
        results: dict[str, str] = {}
        for group_name in groups:
            destination_path = destinations[group_name]
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                destination = sqlite3.connect(destination_path, timeout=10)
            except sqlite3.Error as exc:
                raise MigrationError(
                    f"could not open destination database: {destination_path}"
                ) from exc
            try:
                existing_objects = _schema_objects(destination)
                if existing_objects:
                    _verify_group(source_connection, destination, group_name)
                    results[group_name] = "already copied and verified"
                    continue
                destination.execute("BEGIN IMMEDIATE")
                try:
                    for table, ddl in GROUPS[group_name].items():
                        destination.execute(ddl)
                        columns = _columns(source_connection, table)
                        quoted_columns = ", ".join(
                            _quote_identifier(column) for column in columns
                        )
                        placeholders = ", ".join("?" for _ in columns)
                        destination.executemany(
                            f"INSERT INTO {_quote_identifier(table)} "  # nosec B608
                            f"({quoted_columns}) VALUES ({placeholders})",
                            _rows(source_connection, table),
                        )
                    if group_name == "workflow":
                        _set_history_sequence(
                            destination, _history_sequence(source_connection)
                        )
                    destination.commit()
                except BaseException:
                    destination.rollback()
                    raise
                _verify_group(source_connection, destination, group_name)
                results[group_name] = "copied and verified"
            finally:
                destination.close()
        return results


def verify(
    source_path: str | Path,
    workflow_path: str | Path,
    scheduler_path: str | Path,
) -> dict[str, str]:
    """Verify copied destinations against the unchanged legacy source."""
    source = _database_path(source_path, must_exist=True)
    destinations = {
        "workflow": _database_path(workflow_path),
        "scheduler": _database_path(scheduler_path),
    }
    _ensure_distinct_paths(
        [source, destinations["workflow"], destinations["scheduler"]]
    )
    with closing(_connect_read_only(source)) as source_connection:
        source_connection.execute("BEGIN")
        groups = _inspect_source(source_connection)
        results: dict[str, str] = {}
        for group_name in groups:
            if not destinations[group_name].is_file():
                raise MigrationError(
                    f"{group_name} destination database does not exist"
                )
            with closing(_connect_read_only(destinations[group_name])) as destination:
                _verify_group(source_connection, destination, group_name)
            results[group_name] = "verified"
        return results


def _verify_backup(source: sqlite3.Connection, backup: sqlite3.Connection) -> None:
    source_result = source.execute("PRAGMA integrity_check").fetchone()
    backup_result = backup.execute("PRAGMA integrity_check").fetchone()
    if source_result != ("ok",) or backup_result != ("ok",):
        raise MigrationError("source or backup failed SQLite integrity_check")
    source_tables = _user_tables(source)
    backup_tables = _user_tables(backup)
    if (
        source_tables != backup_tables
        or _schema_objects(source) != _schema_objects(backup)
    ):
        raise MigrationError("backup schema inventory does not match source")
    for table in source_tables:
        if _table_sql(source, table) != _table_sql(backup, table):
            raise MigrationError(f"backup schema verification failed for {table}")
        if _all_rows(source, table) != _all_rows(backup, table):
            raise MigrationError(f"backup row verification failed for {table}")
    if _sequence_rows(source) != _sequence_rows(backup):
        raise MigrationError("backup AUTOINCREMENT state verification failed")
    if (
        "action_audit" in source_tables
        and _rows(source, "action_audit") != _rows(backup, "action_audit")
    ):
        raise MigrationError("action_audit backup verification failed")



def _assert_no_external_dependencies(connection: sqlite3.Connection) -> None:
    """Refuse finalization when other schema objects depend on legacy tables.

    SQLite does not expose a complete dependency catalog for views/triggers.
    Views are compiled under an authorizer to discover their actual table reads;
    triggers are checked conservatively by identifier occurrence and any
    ambiguous reference is treated as a dependency.
    """
    legacy_tables = _user_tables(connection) & ALL_OPERATIONAL_TABLES
    if not legacy_tables:
        return

    legacy_table_names = {table.casefold() for table in legacy_tables}
    for table in sorted(_user_tables(connection) - legacy_tables):
        rows = connection.execute(
            f"PRAGMA foreign_key_list({_quote_identifier(table)})"
        ).fetchall()
        for row in rows:
            referenced_table = str(row[2])
            if referenced_table.casefold() in legacy_table_names:
                raise MigrationError(
                    f"cannot finalize: table {table} has a foreign key referencing "
                    f"legacy table {referenced_table}"
                )

    views = connection.execute(
        "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name"
    ).fetchall()
    for (view_name_raw,) in views:
        view_name = str(view_name_raw)
        reads: set[str] = set()

        def authorizer(
            action: int,
            arg1: str | None,
            arg2: str | None,
            database_name: str | None,
            trigger_name: str | None,
            _reads: set[str] = reads,
        ) -> int:
            if action == sqlite3.SQLITE_READ and arg1 is not None:
                _reads.add(arg1)
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorizer)
        try:
            connection.execute(
                f"SELECT * FROM {_quote_identifier(view_name)} LIMIT 0"  # nosec B608
            ).fetchall()
        except sqlite3.Error as exc:
            raise MigrationError(
                f"cannot safely inspect view dependencies for {view_name}: {exc}"
            ) from exc
        finally:
            connection.set_authorizer(None)
        dependencies = {
            name for name in reads if name.casefold() in legacy_table_names
        }
        if dependencies:
            raise MigrationError(
                f"cannot finalize: view {view_name} depends on legacy table(s): "
                + ", ".join(sorted(dependencies))
            )

    triggers = connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
    ).fetchall()
    for trigger_name_raw, trigger_sql_raw in triggers:
        trigger_name = str(trigger_name_raw)
        trigger_sql = str(trigger_sql_raw or "")
        for table in legacy_tables:
            # Conservative token match: quoted and unquoted identifiers are
            # recognized. String/comment matches may reject a safe trigger,
            # but can never silently permit a known dependency.
            pattern = (
                r'(?<![A-Za-z0-9_])(?:"' + re.escape(table) + r'"|'
                + r'`' + re.escape(table) + r'`|'
                + r'\[' + re.escape(table) + r'\]|'
                + re.escape(table) + r')(?![A-Za-z0-9_])'
            )
            if re.search(pattern, trigger_sql, flags=re.IGNORECASE):
                raise MigrationError(
                    f"cannot finalize: trigger {trigger_name} may depend on "
                    f"legacy table {table}; review/remove the trigger explicitly"
                )


def _create_verified_backup(source_path: Path, backup_path: Path) -> None:
    """Create a verified exclusive backup and remove only our partial file.

    The identity checks reduce (but do not eliminate) path-replacement races
    around sqlite3.connect(), which accepts a path rather than an open fd.
    """
    descriptor = os.open(
        backup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
    )
    descriptor_info = os.fstat(descriptor)
    identity = (descriptor_info.st_dev, descriptor_info.st_ino)
    os.close(descriptor)

    try:
        path_info = backup_path.lstat()
        if (
            (path_info.st_dev, path_info.st_ino) != identity
            or backup_path.is_symlink()
        ):
            raise MigrationError("backup path identity changed during creation")
        with closing(sqlite3.connect(source_path, timeout=10)) as source_connection:
            with closing(sqlite3.connect(backup_path, timeout=10)) as backup_connection:
                path_info = backup_path.lstat()
                if (
            (path_info.st_dev, path_info.st_ino) != identity
            or backup_path.is_symlink()
        ):
                    raise MigrationError("backup path identity changed before opening")
                source_connection.backup(backup_connection)
                path_info = backup_path.lstat()
                if (
            (path_info.st_dev, path_info.st_ino) != identity
            or backup_path.is_symlink()
        ):
                    raise MigrationError("backup path identity changed during backup")
                _verify_backup(source_connection, backup_connection)
    except BaseException:
        try:
            current = backup_path.lstat()
            if (
                (current.st_dev, current.st_ino) == identity
                and not backup_path.is_symlink()
            ):
                backup_path.unlink()
        except FileNotFoundError:
            pass
        raise


def finalize(
    source_path: str | Path,
    workflow_path: str | Path,
    scheduler_path: str | Path,
    backup_path: str | Path,
    *,
    confirm_drop_legacy_tables: bool = False,
) -> dict[str, str]:
    """Back up, re-verify, then explicitly remove only the five legacy tables."""
    if not confirm_drop_legacy_tables:
        raise MigrationError(
            "source finalization requires explicit --confirm-drop-legacy-tables"
        )
    source = _database_path(source_path, must_exist=True)
    backup_file = _database_path(backup_path)
    destinations = {
        "workflow": _database_path(workflow_path),
        "scheduler": _database_path(scheduler_path),
    }
    _ensure_distinct_paths(
        [source, backup_file, destinations["workflow"], destinations["scheduler"]]
    )
    if backup_file.exists():
        raise MigrationError(
            f"backup path already exists; refusing to overwrite: {backup_file}"
        )
    verified = verify(source, destinations["workflow"], destinations["scheduler"])
    with closing(_connect_read_only(source)) as preflight_connection:
        preflight_connection.execute("BEGIN")
        _inspect_source(preflight_connection)
        _assert_no_external_dependencies(preflight_connection)
    backup_file.parent.mkdir(parents=True, exist_ok=True)
    _create_verified_backup(source, backup_file)

    # Revalidate both destinations against the locked source immediately before DROP.
    destination_connections: list[sqlite3.Connection] = []
    with (
        closing(sqlite3.connect(source, timeout=10)) as source_connection,
        ExitStack() as stack,
    ):
        backup_connection = stack.enter_context(
            closing(_connect_read_only(backup_file))
        )
        source_connection.execute("BEGIN IMMEDIATE")
        try:
            _verify_backup(source_connection, backup_connection)
            groups = _inspect_source(source_connection)
            _assert_no_external_dependencies(source_connection)
            for group_name in groups:
                destination_connection = stack.enter_context(
                    closing(
                    sqlite3.connect(destinations[group_name], timeout=10)
                )
                )
                destination_connection.execute("BEGIN IMMEDIATE")
                _verify_group(source_connection, destination_connection, group_name)
                destination_connections.append(destination_connection)
            for table in ALL_OPERATIONAL_TABLES:
                if table in _user_tables(source_connection):
                    source_connection.execute(
                        f"DROP TABLE {_quote_identifier(table)}"
                    )

            # Validate the uncommitted source state before any irreversible commit.
            leftovers = _user_tables(source_connection) & ALL_OPERATIONAL_TABLES
            if leftovers:
                raise MigrationError(
                    "source finalization incomplete: "
                    + ", ".join(sorted(leftovers))
                )
            if "action_audit" in _user_tables(source_connection):
                if _rows(source_connection, "action_audit") != _rows(
                    backup_connection, "action_audit"
                ):
                    raise MigrationError("action_audit changed during finalization")

            # Commit destinations first and the source deletion last. If either
            # destination commit fails, the source transaction can still roll back
            # and retain the legacy tables. The files are not cross-DB atomic, so a
            # destination may contain a verified copy if a later commit fails.
            for destination_connection in destination_connections:
                destination_connection.commit()
            source_connection.commit()
        except BaseException:
            source_connection.rollback()
            for destination_connection in destination_connections:
                destination_connection.rollback()
            raise
    return {**verified, "source": "legacy tables removed; verified backup retained"}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Safely migrate legacy workflow/scheduler tables "
            "out of the action audit DB."
        )
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    inspect_parser = subparsers.add_parser(
        "inspect", help="validate and count legacy source rows"
    )
    inspect_parser.add_argument("--source", required=True)
    for command in ("copy", "verify", "finalize"):
        command_parser = subparsers.add_parser(command)
        command_parser.add_argument("--source", required=True)
        command_parser.add_argument("--workflow-database", required=True)
        command_parser.add_argument("--scheduler-database", required=True)
        if command == "finalize":
            command_parser.add_argument("--backup", required=True)
            command_parser.add_argument(
                "--confirm-drop-legacy-tables", action="store_true"
            )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "inspect":
            result: dict[str, Any] = inspect(args.source)
        elif args.command == "copy":
            result = copy(
                args.source, args.workflow_database, args.scheduler_database
            )
        elif args.command == "verify":
            result = verify(
                args.source, args.workflow_database, args.scheduler_database
            )
        else:
            result = finalize(
                args.source,
                args.workflow_database,
                args.scheduler_database,
                args.backup,
                confirm_drop_legacy_tables=args.confirm_drop_legacy_tables,
            )
    except (MigrationError, sqlite3.Error, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    for name, value in result.items():
        print(f"{name}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
