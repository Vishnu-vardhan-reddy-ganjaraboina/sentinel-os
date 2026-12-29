from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from sentinel.plugins.state_store import SQLitePluginStateStore


def _store_with_state(tmp_path, state: str) -> SQLitePluginStateStore:
    store = SQLitePluginStateStore(tmp_path / "plugins.sqlite3")
    connection = store._connect()
    try:
        connection.execute(
            "INSERT INTO plugin_registry "
            "(plugin_id, version, owner_id, manifest_json, state, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "guard-test",
                "1.0.0",
                "owner-1",
                "{}",
                state,
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return store


@pytest.mark.parametrize("require_enabled", [False, True])
def test_execution_guard_rejects_missing_durable_registration(
    tmp_path,
    require_enabled: bool,
) -> None:
    store = SQLitePluginStateStore(tmp_path / "plugins.sqlite3")
    with pytest.raises(PermissionError, match="not durably registered"):
        with store.execution_guard(
            "missing-plugin",
            "1.0.0",
            require_enabled=require_enabled,
        ):
            pytest.fail("Missing durable registration must never be admitted.")


def test_execution_guard_allows_registered_disabled_state_for_lifecycle(
    tmp_path,
) -> None:
    store = _store_with_state(tmp_path, "disabled")
    with store.execution_guard("guard-test", "1.0.0"):
        pass


def test_execution_guard_rejects_disabled_state_when_enabled_is_required(
    tmp_path,
) -> None:
    store = _store_with_state(tmp_path, "disabled")
    with pytest.raises(PermissionError, match="not durably enabled"):
        with store.execution_guard(
            "guard-test",
            "1.0.0",
            require_enabled=True,
        ):
            pytest.fail("Disabled plugin must not pass enabled-only admission.")


@pytest.mark.parametrize("state", ["revoked", "unrecognized-state"])
def test_execution_guard_rejects_revoked_or_unknown_persisted_state(
    tmp_path,
    state: str,
) -> None:
    store = _store_with_state(tmp_path, state)
    expected = "trust has been revoked" if state == "revoked" else "state is invalid"
    with pytest.raises(PermissionError, match=expected):
        with store.execution_guard("guard-test", "1.0.0"):
            pytest.fail("Revoked and unknown states must fail closed.")


def test_execution_guard_rejects_revocation_table_entry(tmp_path) -> None:
    store = _store_with_state(tmp_path, "disabled")
    connection = store._connect()
    try:
        connection.execute(
            "INSERT INTO plugin_revocations "
            "(plugin_id, version, reason, revoked_at) VALUES (?, ?, ?, ?)",
            (
                "guard-test",
                "1.0.0",
                "test revocation",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(PermissionError, match="trust has been revoked"):
        with store.execution_guard("guard-test", "1.0.0"):
            pytest.fail("Revocation table entry must always deny admission.")

def test_revocation_blocks_admissions_after_existing_guard_exits(tmp_path) -> None:
    store = _store_with_state(tmp_path, "enabled")

    with store.execution_guard("guard-test", "1.0.0", require_enabled=True):
        # The current admission is already committed and may finish.
        store.revoke("guard-test", "1.0.0", "security review")

    with pytest.raises(PermissionError, match="trust has been revoked"):
        with store.execution_guard("guard-test", "1.0.0"):
            pytest.fail("Revocation must block every later admission.")

    assert store.is_revoked("guard-test", "1.0.0")
    assert store.records()[0].state == "revoked"


def test_failed_revocation_rolls_back_revocation_record(tmp_path) -> None:
    store = SQLitePluginStateStore(tmp_path / "plugins.sqlite3")

    with pytest.raises(KeyError, match="not found"):
        store.revoke("missing-plugin", "1.0.0", "unknown registration")

    assert not store.is_revoked("missing-plugin", "1.0.0")
    assert store.revoked_records() == ()


def test_concurrent_revocation_and_transition_leave_plugin_revoked(
    tmp_path,
) -> None:
    store = _store_with_state(tmp_path, "registered")
    barrier = Barrier(2)

    def start_transition() -> str:
        barrier.wait()
        try:
            store.begin_transition("guard-test", "1.0.0", "load")
        except PermissionError:
            return "blocked-by-revocation"
        return "transition-claimed"

    def revoke_plugin() -> None:
        barrier.wait()
        store.revoke("guard-test", "1.0.0", "concurrent security revocation")

    with ThreadPoolExecutor(max_workers=2) as executor:
        transition = executor.submit(start_transition)
        revocation = executor.submit(revoke_plugin)
        transition_result = transition.result()
        revocation.result()

    assert transition_result in {"blocked-by-revocation", "transition-claimed"}
    assert store.is_revoked("guard-test", "1.0.0")
    assert store.records()[0].state == "revoked"
    with pytest.raises(PermissionError, match="trust has been revoked"):
        with store.execution_guard("guard-test", "1.0.0"):
            pytest.fail("Concurrent revocation must block later execution.")
