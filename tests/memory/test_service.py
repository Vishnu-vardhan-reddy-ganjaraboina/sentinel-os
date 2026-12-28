from datetime import timedelta

import pytest

from sentinel.memory.constants import MemoryType
from sentinel.memory.manager import MemoryManager
from sentinel.memory.service import MemoryService


def test_manager_property() -> None:
    manager = MemoryManager()
    service = MemoryService(manager)

    assert service.manager is manager


def test_create() -> None:
    service = MemoryService()

    entry = service.create(
        "memory.1",
        "hello",
    )

    assert entry.id == "memory.1"
    assert entry.content == "hello"
    assert service.exists("memory.1")


def test_create_with_options() -> None:
    service = MemoryService()

    entry = service.create(
        "memory.1",
        {"value": 42},
        importance=5,
        memory_type=MemoryType.LONG_TERM,
        ttl=timedelta(hours=1),
    )

    assert entry.importance == 5
    assert entry.memory_type == MemoryType.LONG_TERM
    assert entry.expired is False


def test_get() -> None:
    service = MemoryService()

    created = service.create(
        "memory.1",
        "hello",
    )

    assert service.get("memory.1") is created


def test_remove() -> None:
    service = MemoryService()

    service.create(
        "memory.1",
        "hello",
    )

    service.remove("memory.1")

    assert not service.exists("memory.1")


def test_search() -> None:
    service = MemoryService()

    service.create(
        "memory.1",
        "Sentinel operating system",
    )
    service.create(
        "memory.2",
        "Python programming",
    )

    results = service.search("sentinel")

    assert len(results) == 1
    assert results[0].id == "memory.1"


def test_archive() -> None:
    service = MemoryService()

    service.create(
        "memory.1",
        "hello",
    )

    entry = service.archive("memory.1")

    assert entry.status.value == "archived"


def test_delete() -> None:
    service = MemoryService()

    service.create(
        "memory.1",
        "hello",
    )

    entry = service.delete("memory.1")

    assert entry.status.value == "deleted"


def test_clear() -> None:
    service = MemoryService()

    service.create("memory.1", "one")
    service.create("memory.2", "two")

    service.clear()

    assert len(service) == 0


def test_list() -> None:
    service = MemoryService()

    first = service.create("memory.1", "one")
    second = service.create("memory.2", "two")

    assert service.list() == [first, second]


def test_len() -> None:
    service = MemoryService()

    assert len(service) == 0

    service.create("memory.1", "hello")

    assert len(service) == 1


def test_session_scoped_memory_isolated_between_users():
    from sentinel.memory.exceptions import MemoryNotFoundError
    from sentinel.security.constants import Role
    from sentinel.security.credentials import SecurityCredentials
    from sentinel.security.identity import SecurityIdentity
    from sentinel.security.service import SecurityService

    security = SecurityService()
    credentials_a = SecurityCredentials("user-a", "user-a-secret")
    credentials_b = SecurityCredentials("user-b", "user-b-secret")
    security.register_identity(
        SecurityIdentity("user-a", "User A", {Role.USER}), credentials_a
    )
    security.register_identity(
        SecurityIdentity("user-b", "User B", {Role.USER}), credentials_b
    )
    session_a = security.create_session(credentials_a)
    session_b = security.create_session(credentials_b)
    assert session_a is not None and session_b is not None
    service = MemoryService.with_security_manager(security)

    service.create_for_session(session_a, "same-id", "private A")
    service.create_for_session(session_b, "same-id", "private B")

    assert service.get_for_session(session_a, "same-id").content == "private A"
    assert service.get_for_session(session_b, "same-id").content == "private B"
    assert [
        entry.content
        for entry in service.search_for_session(session_a, "private")
    ] == ["private A"]
    assert len(service.list_for_session(session_b)) == 1

    service.remove_for_session(session_a, "same-id")
    with pytest.raises(MemoryNotFoundError):
        service.get_for_session(session_a, "same-id")
    assert service.get_for_session(session_b, "same-id").content == "private B"


def test_session_scoped_memory_rejects_revoked_session():
    from sentinel.security.constants import Role
    from sentinel.security.credentials import SecurityCredentials
    from sentinel.security.identity import SecurityIdentity
    from sentinel.security.service import SecurityService

    security = SecurityService()
    identity = SecurityIdentity("revoked-user", "Revoked", {Role.USER})
    credentials = SecurityCredentials("revoked-user", "revoked-secret")
    security.register_identity(identity, credentials)
    session = security.create_session(credentials)
    assert session is not None
    service = MemoryService.with_security_manager(security)
    service.create_for_session(session, "private", "secret")
    security.revoke_session(session.token)

    with pytest.raises(PermissionError, match="invalid or revoked"):
        service.get_for_session(session, "private")


def test_session_bound_service_does_not_expose_raw_manager():
    from sentinel.security.constants import Role
    from sentinel.security.credentials import SecurityCredentials
    from sentinel.security.identity import SecurityIdentity
    from sentinel.security.service import SecurityService

    security = SecurityService()
    credentials = SecurityCredentials("private-manager-user", "secret")
    security.register_identity(
        SecurityIdentity("private-manager-user", "Private Manager", {Role.USER}),
        credentials,
    )
    service = MemoryService.with_security_manager(security)
    with pytest.raises(PermissionError, match="raw memory manager"):
        _ = service.manager


def test_secure_mode_rejects_unscoped_system_memory_operations() -> None:
    from sentinel.memory.access import MemoryAccessMode

    service = MemoryService(access_mode=MemoryAccessMode.SECURE)

    with pytest.raises(PermissionError, match="Unscoped system-memory"):
        service.create("system-note", "not available")
    with pytest.raises(PermissionError, match="Unscoped system-memory"):
        service.list()
    with pytest.raises(PermissionError, match="Unscoped system-memory"):
        len(service)
    with pytest.raises(PermissionError, match="raw memory manager"):
        _ = service.manager


def test_secure_memory_mode_cannot_be_downgraded() -> None:
    from sentinel.memory.access import MemoryAccessMode

    service = MemoryService(access_mode=MemoryAccessMode.SECURE)
    with pytest.raises(ValueError, match="cannot be downgraded"):
        service._configure_access_mode(MemoryAccessMode.LOCAL_ONLY)
