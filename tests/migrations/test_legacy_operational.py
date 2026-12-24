from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from sentinel.migrations.legacy_operational import (
    GROUPS,
    MigrationError,
    copy,
    finalize,
    inspect,
    verify,
)


def _make_legacy_database(
    path: Path, *, workflow: bool = True, scheduler: bool = True
) -> None:
    with sqlite3.connect(path) as connection:
        if workflow:
            for ddl in GROUPS["workflow"].values():
                connection.execute(ddl)
            connection.execute(
                "INSERT INTO secure_workflows VALUES (?, ?, ?, ?, ?)",
                ("wf-a", "1", "owner-a", "fingerprint-a", "2026-01-01T00:00:00Z"),
            )
            connection.execute(
                "INSERT INTO workflow_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("run-a", "wf-a", "1", "owner-a", "completed", 2,
                 "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z", "task-a"),
            )
            connection.execute(
                "INSERT INTO workflow_history VALUES (?, ?, ?, ?, ?, ?, ?)",
                (4, "run-a", "owner-a", "workflow.run.completed", "run:run-a",
                 "fingerprint-a", "2026-01-01T00:01:00Z"),
            )
            connection.execute(
                "UPDATE sqlite_sequence SET seq=91 WHERE name='workflow_history'"
            )
        if scheduler:
            for ddl in GROUPS["scheduler"].values():
                connection.execute(ddl)
            connection.execute(
                "INSERT INTO secure_schedules VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("schedule-a", "wf-a", "1", "fingerprint-a", "owner-a", 60.0,
                 "2026-01-01T00:02:00Z", None, "paused"),
            )
            connection.execute(
                "INSERT INTO scheduled_occurrences VALUES (?, ?, ?, ?, ?)",
                ("occ-a", "schedule-a", "2026-01-01T00:02:00Z", "completed", "run-a"),
            )
        connection.execute(
            "CREATE TABLE action_audit ("
            "sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_json TEXT NOT NULL, "
            "previous_hash TEXT NOT NULL, event_hash TEXT NOT NULL UNIQUE)"
        )
        connection.execute(
            "INSERT INTO action_audit(event_json, previous_hash, event_hash) "
            "VALUES (?, ?, ?)",
            ('{"event":"preserve"}', "0" * 64, "1" * 64),
        )
        connection.execute(
            "CREATE TABLE unrelated_state (id INTEGER PRIMARY KEY, value TEXT)"
        )
        connection.execute(
            "CREATE TABLE control_audit_events ("
            "sequence INTEGER PRIMARY KEY, event_json TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO control_audit_events VALUES "
            "(1, '{\"event\":\"control-preserve\"}')"
        )
        connection.execute("INSERT INTO unrelated_state VALUES (1, 'keep-me')")
        connection.execute('CREATE TABLE "unusual""table" (id INTEGER, value TEXT)')
        connection.execute("INSERT INTO \"unusual\"\"table\" VALUES (1, 'quoted')")


def _tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as connection:
        return {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
            if not str(row[0]).startswith("sqlite_")
        }


def test_inspect_counts_all_legacy_rows_without_modifying_source(
    tmp_path: Path,
) -> None:
    source = tmp_path / "legacy.sqlite3"
    _make_legacy_database(source)

    counts = inspect(source)

    assert counts == {
        "secure_workflows": 1,
        "workflow_runs": 1,
        "workflow_history": 1,
        "secure_schedules": 1,
        "scheduled_occurrences": 1,
    }
    assert _tables(source) == {
        "secure_workflows", "workflow_runs", "workflow_history",
        "secure_schedules", "scheduled_occurrences", "action_audit",
        "unrelated_state", "control_audit_events", 'unusual"table',
    }


def test_copy_verify_and_repeat_copy_preserve_rows_and_sequence(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    _make_legacy_database(source)

    first = copy(source, workflow, scheduler)
    second = copy(source, workflow, scheduler)

    assert first == {
        "workflow": "copied and verified",
        "scheduler": "copied and verified",
    }
    assert second == {
        "workflow": "already copied and verified",
        "scheduler": "already copied and verified",
    }
    assert verify(source, workflow, scheduler) == {
        "workflow": "verified", "scheduler": "verified"
    }
    with sqlite3.connect(workflow) as connection:
        assert connection.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='workflow_history'"
        ).fetchone() == (91,)


def test_workflow_only_source_does_not_require_scheduler_destination(
    tmp_path: Path,
) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    _make_legacy_database(source, workflow=True, scheduler=False)

    assert copy(source, workflow, scheduler) == {"workflow": "copied and verified"}
    assert verify(source, workflow, scheduler) == {"workflow": "verified"}
    assert not scheduler.exists()


def test_scheduler_only_source_does_not_require_workflow_destination(
    tmp_path: Path,
) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    _make_legacy_database(source, workflow=False, scheduler=True)

    assert copy(source, workflow, scheduler) == {"scheduler": "copied and verified"}
    assert verify(source, workflow, scheduler) == {"scheduler": "verified"}
    assert not workflow.exists()


def test_incomplete_group_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE secure_workflows (workflow_id TEXT)")

    with pytest.raises(MigrationError, match="group is incomplete"):
        inspect(source)


def test_wrong_schema_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE secure_workflows (workflow_id TEXT)")
        connection.execute(
            "CREATE TABLE workflow_runs (run_id TEXT, workflow_id TEXT, version TEXT, "
            "owner_id TEXT, status TEXT, completed_steps INTEGER, created_at TEXT, "
            "updated_at TEXT, task_id TEXT)"
        )
        connection.execute(
            "CREATE TABLE workflow_history (sequence INTEGER, run_id TEXT, "
            "owner_id TEXT, "
            "operation TEXT, resource TEXT, fingerprint TEXT, created_at TEXT)"
        )

    with pytest.raises(MigrationError, match="schema does not exactly match"):
        inspect(source)


def test_custom_index_or_trigger_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    _make_legacy_database(source, scheduler=False)
    with sqlite3.connect(source) as connection:
        connection.execute(
            "CREATE INDEX custom_workflow_owner ON secure_workflows(owner_id)"
        )

    with pytest.raises(MigrationError, match="custom indexes"):
        inspect(source)


def test_custom_trigger_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    _make_legacy_database(source, scheduler=False)
    with sqlite3.connect(source) as connection:
        connection.execute(
            "CREATE TRIGGER workflow_guard AFTER INSERT ON secure_workflows "
            "BEGIN SELECT 1; END"
        )

    with pytest.raises(MigrationError, match="unsupported triggers"):
        inspect(source)


def test_conflicting_destination_is_not_overwritten(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    _make_legacy_database(source)
    with sqlite3.connect(workflow) as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER)")

    with pytest.raises(MigrationError, match="unexpected or missing schema objects"):
        copy(source, workflow, scheduler)


def test_finalize_requires_explicit_confirmation_and_verified_destinations(
    tmp_path: Path,
) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _make_legacy_database(source)
    copy(source, workflow, scheduler)

    with pytest.raises(MigrationError, match="explicit"):
        finalize(source, workflow, scheduler, backup)
    assert source.exists()
    assert not backup.exists()


def test_finalize_creates_verified_backup_and_drops_only_legacy_tables(
    tmp_path: Path,
) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _make_legacy_database(source)
    copy(source, workflow, scheduler)

    result = finalize(
        source, workflow, scheduler, backup,
        confirm_drop_legacy_tables=True,
    )

    assert result["source"] == "legacy tables removed; verified backup retained"
    assert _tables(source) == {
        "action_audit", "control_audit_events", "unrelated_state", 'unusual"table'
    }
    assert _tables(backup) == {
        "secure_workflows", "workflow_runs", "workflow_history",
        "secure_schedules", "scheduled_occurrences", "action_audit",
        "unrelated_state", "control_audit_events", 'unusual"table',
    }
    with (
        sqlite3.connect(source) as source_connection,
        sqlite3.connect(backup) as backup_connection,
    ):
        assert source_connection.execute("SELECT * FROM action_audit").fetchall() == (
            backup_connection.execute("SELECT * FROM action_audit").fetchall()
        )
        assert source_connection.execute(
            "SELECT * FROM unrelated_state"
        ).fetchall() == backup_connection.execute(
            "SELECT * FROM unrelated_state"
        ).fetchall()
        assert source_connection.execute(
            'SELECT * FROM "unusual""table"'
        ).fetchall() == backup_connection.execute(
            'SELECT * FROM "unusual""table"'
        ).fetchall()
        assert source_connection.execute(
            "SELECT * FROM control_audit_events"
        ).fetchall() == backup_connection.execute(
            "SELECT * FROM control_audit_events"
        ).fetchall() == [(1, '{"event":"control-preserve"}')]


def test_finalize_refuses_existing_backup_without_touching_source(
    tmp_path: Path,
) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _make_legacy_database(source)
    copy(source, workflow, scheduler)
    backup.write_bytes(b"operator-owned")

    with pytest.raises(MigrationError, match="refusing to overwrite"):
        finalize(
            source, workflow, scheduler, backup,
            confirm_drop_legacy_tables=True,
        )
    assert backup.read_bytes() == b"operator-owned"
    assert "secure_workflows" in _tables(source)




def _assert_finalize_refuses_dependency(
    tmp_path: Path, dependency_sql: str, expected_message: str
) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _make_legacy_database(source)
    with sqlite3.connect(source) as connection:
        connection.executescript(dependency_sql)
    copy(source, workflow, scheduler)

    with pytest.raises(MigrationError, match=expected_message):
        finalize(
            source, workflow, scheduler, backup,
            confirm_drop_legacy_tables=True,
        )

    assert "secure_workflows" in _tables(source)
    assert not backup.exists()


def test_finalize_rejects_view_dependency(tmp_path: Path) -> None:
    _assert_finalize_refuses_dependency(
        tmp_path,
        "CREATE VIEW workflow_summary AS SELECT workflow_id FROM secure_workflows",
        "view workflow_summary depends on legacy table",
    )


def test_finalize_rejects_external_foreign_key_dependency(tmp_path: Path) -> None:
    _assert_finalize_refuses_dependency(
        tmp_path,
        "CREATE TABLE external_refs (id INTEGER PRIMARY KEY, "
        "workflow_id TEXT REFERENCES secure_workflows(workflow_id))",
        "foreign key referencing legacy table secure_workflows",
    )


def test_finalize_rejects_external_trigger_dependency(tmp_path: Path) -> None:
    _assert_finalize_refuses_dependency(
        tmp_path,
        "CREATE TABLE trigger_owner (id INTEGER PRIMARY KEY, value TEXT); "
        "CREATE TRIGGER external_workflow_trigger AFTER INSERT ON trigger_owner "
        "BEGIN UPDATE secure_workflows SET updated_at='changed'; END",
        "trigger external_workflow_trigger may depend on legacy table secure_workflows",
    )



def test_finalize_allows_unrelated_views_and_triggers(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _make_legacy_database(source)
    with sqlite3.connect(source) as connection:
        connection.executescript(
            "CREATE VIEW unrelated_view AS SELECT value FROM unrelated_state; "
            "CREATE TABLE trigger_owner (id INTEGER PRIMARY KEY); "
            "CREATE TRIGGER unrelated_trigger AFTER INSERT ON trigger_owner "
            "BEGIN UPDATE unrelated_state SET value='trigger-ran' WHERE id=1; END"
        )
    copy(source, workflow, scheduler)

    finalize(
        source, workflow, scheduler, backup,
        confirm_drop_legacy_tables=True,
    )

    with sqlite3.connect(source) as connection:
        assert connection.execute("SELECT * FROM unrelated_view").fetchall() == [
            ("keep-me",)
        ]
        connection.execute("INSERT INTO trigger_owner DEFAULT VALUES")
        assert connection.execute(
            "SELECT value FROM unrelated_state WHERE id=1"
        ).fetchone() == ("trigger-ran",)

def test_failed_backup_verification_removes_only_partial_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sentinel.migrations import legacy_operational

    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _make_legacy_database(source)
    copy(source, workflow, scheduler)
    original_verify_backup = legacy_operational._verify_backup

    def fail_backup_verification(
        source_connection: sqlite3.Connection, backup_connection: sqlite3.Connection
    ) -> None:
        raise MigrationError("injected backup verification failure")

    monkeypatch.setattr(
        legacy_operational, "_verify_backup", fail_backup_verification
    )
    with pytest.raises(MigrationError, match="injected backup verification failure"):
        finalize(
            source, workflow, scheduler, backup,
            confirm_drop_legacy_tables=True,
        )
    assert not backup.exists()
    assert "secure_workflows" in _tables(source)

    monkeypatch.setattr(
        legacy_operational, "_verify_backup", original_verify_backup
    )
    result = finalize(
        source, workflow, scheduler, backup,
        confirm_drop_legacy_tables=True,
    )
    assert result["source"] == "legacy tables removed; verified backup retained"

def test_destination_row_tampering_fails_verify(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    _make_legacy_database(source)
    copy(source, workflow, scheduler)
    with sqlite3.connect(workflow) as connection:
        connection.execute("UPDATE secure_workflows SET owner_id='other-owner'")

    with pytest.raises(MigrationError, match="row verification failed"):
        verify(source, workflow, scheduler)


def test_hardlinked_source_and_destination_are_rejected(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    alias = tmp_path / "legacy-alias.sqlite3"
    _make_legacy_database(source)
    try:
        alias.hardlink_to(source)
    except OSError as exc:
        pytest.skip(f"hard links are unavailable: {exc}")

    with pytest.raises(MigrationError, match="same underlying file"):
        copy(source, alias, tmp_path / "scheduler.sqlite3")


def test_symlink_source_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "legacy.sqlite3"
    link = tmp_path / "legacy-link.sqlite3"
    _make_legacy_database(source)
    try:
        link.symlink_to(source)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    with pytest.raises(MigrationError, match="symlink/reparse point"):
        inspect(link)


def test_finalize_rechecks_destination_after_source_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sentinel.migrations import legacy_operational

    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _make_legacy_database(source)
    copy(source, workflow, scheduler)
    original_verify = legacy_operational.verify

    def verify_then_change_source(
        source_path: str | Path,
        workflow_path: str | Path,
        scheduler_path: str | Path,
    ) -> dict[str, str]:
        result = original_verify(source_path, workflow_path, scheduler_path)
        with sqlite3.connect(source) as connection:
            connection.execute(
                "UPDATE secure_workflows SET owner_id='changed-after-copy'"
            )
        return result

    monkeypatch.setattr(legacy_operational, "verify", verify_then_change_source)

    with pytest.raises(MigrationError, match="row verification failed"):
        finalize(
            source, workflow, scheduler, backup,
            confirm_drop_legacy_tables=True,
        )

    assert "secure_workflows" in _tables(source)
    assert backup.exists()

def test_finalize_destination_commit_failure_preserves_legacy_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sentinel.migrations import legacy_operational

    source = tmp_path / "legacy.sqlite3"
    workflow = tmp_path / "workflow.sqlite3"
    scheduler = tmp_path / "scheduler.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _make_legacy_database(source)
    copy(source, workflow, scheduler)

    original_connect = sqlite3.connect

    class CommitFailingConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        def __getattr__(self, name: str):
            return getattr(self._connection, name)

        def commit(self) -> None:
            raise sqlite3.OperationalError("injected scheduler commit failure")

    def connect_with_scheduler_commit_failure(database, *args, **kwargs):
        connection = original_connect(database, *args, **kwargs)
        if Path(database) == scheduler:
            return CommitFailingConnection(connection)
        return connection

    monkeypatch.setattr(
        legacy_operational.sqlite3, "connect", connect_with_scheduler_commit_failure
    )

    with pytest.raises(
        sqlite3.OperationalError, match="injected scheduler commit failure"
    ):
        finalize(
            source, workflow, scheduler, backup,
            confirm_drop_legacy_tables=True,
        )

    # The source deletion must remain uncommitted if a destination cannot commit.
    assert _tables(source) >= {
        "secure_workflows", "workflow_runs", "workflow_history",
        "secure_schedules", "scheduled_occurrences", "action_audit",
        "control_audit_events",
    }
    assert backup.exists()
    with original_connect(source) as connection:
        assert connection.execute("SELECT event_json FROM action_audit").fetchall() == [
            ('{"event":"preserve"}',)
        ]
