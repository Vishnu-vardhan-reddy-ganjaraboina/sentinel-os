"""Tests for secure local Ed25519 signing-key storage."""

from __future__ import annotations

import pytest

from sentinel.sync.key_provider import SigningKeyProvider


class FakeCredentialStore:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password


def make_provider(
    store: FakeCredentialStore,
    device_id: str = "device-a",
) -> SigningKeyProvider:
    return SigningKeyProvider(store, device_id)


def test_create_and_load_identity_round_trip() -> None:
    store = FakeCredentialStore()
    provider = make_provider(store)

    created = provider.create_identity()
    loaded = provider.load_identity(created.fingerprint)

    assert loaded.public_key == created.public_key
    assert loaded.fingerprint == created.fingerprint
    assert loaded.private_key.private_bytes_raw() == (
        created.private_key.private_bytes_raw()
    )


def test_create_refuses_to_replace_existing_identity() -> None:
    store = FakeCredentialStore()
    provider = make_provider(store)
    first = provider.create_identity()

    with pytest.raises(FileExistsError):
        provider.create_identity()

    assert provider.load_identity().fingerprint == first.fingerprint


def test_load_does_not_create_missing_identity() -> None:
    store = FakeCredentialStore()
    provider = make_provider(store)

    with pytest.raises(FileNotFoundError):
        provider.load_identity()

    assert store.values == {}


def test_load_rejects_wrong_fingerprint() -> None:
    store = FakeCredentialStore()
    provider = make_provider(store)
    provider.create_identity()

    with pytest.raises(RuntimeError, match="fingerprint"):
        provider.load_identity("0" * 64)


@pytest.mark.parametrize("secret", ["not-base64!", "AAAA", ""])
def test_load_rejects_malformed_or_wrong_length_secret(
    secret: str,
) -> None:
    store = FakeCredentialStore()
    store.values[("sentinel-os-sync-signing-v1", "device-a")] = secret

    with pytest.raises(RuntimeError):
        make_provider(store).load_identity()


def test_private_key_is_not_in_identity_repr() -> None:
    identity = make_provider(FakeCredentialStore()).create_identity()

    assert "private_key" not in repr(identity)
    assert identity.fingerprint in repr(identity)


def test_provider_rejects_invalid_device_id() -> None:
    with pytest.raises(ValueError):
        SigningKeyProvider(FakeCredentialStore(), "")


def test_signing_key_provider_exposes_bound_device_id() -> None:
    provider = make_provider(FakeCredentialStore(), "device-local")

    assert provider.device_id == "device-local"


class FailingCredentialStore(FakeCredentialStore):
    def __init__(self, *, fail_get: bool = False, fail_set: bool = False) -> None:
        super().__init__()
        self.fail_get = fail_get
        self.fail_set = fail_set

    def get_password(self, service: str, username: str) -> str | None:
        if self.fail_get:
            raise RuntimeError("sensitive backend diagnostic")
        return super().get_password(service, username)

    def set_password(self, service: str, username: str, password: str) -> None:
        if self.fail_set:
            raise RuntimeError("sensitive backend diagnostic")
        super().set_password(service, username, password)


def test_credential_store_read_errors_are_sanitized() -> None:
    provider = make_provider(FailingCredentialStore(fail_get=True))
    with pytest.raises(RuntimeError, match="Credential store operation failed") as exc:
        provider.load_identity()
    assert "sensitive backend diagnostic" not in str(exc.value)
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__


def test_credential_store_write_errors_are_sanitized() -> None:
    provider = make_provider(FailingCredentialStore(fail_set=True))
    with pytest.raises(RuntimeError, match="Credential store operation failed") as exc:
        provider.create_identity()
    assert "sensitive backend diagnostic" not in str(exc.value)
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__


def test_concurrent_identity_creation_returns_only_one_identity() -> None:
    from concurrent.futures import ThreadPoolExecutor

    store = FakeCredentialStore()
    provider = make_provider(store)

    def create():
        try:
            return provider.create_identity()
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: create(), range(8)))

    created = [result for result in results if result is not None]
    assert len(created) == 1
    assert provider.load_identity().fingerprint == created[0].fingerprint
