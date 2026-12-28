from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import sentinel.plugins.signatures as signatures_module
from sentinel.plugins.manifest import PluginManifest, PluginOperationDeclaration
from sentinel.plugins.signatures import (
    PluginSignatureError,
    PublisherTrustStore,
    TrustedPublisherKey,
    parse_plugin_manifest_json,
    sign_manifest,
)
from sentinel.plugins.state_store import SQLitePluginStateStore


def _key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def _public_bytes(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )


def _manifest() -> PluginManifest:
    operation = PluginOperationDeclaration(
        "echo",
        "1",
        {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {"echo": {"type": "string"}},
            "required": ["echo"],
            "additionalProperties": False,
        },
        "tests.execution.worker_fixtures:plugin_echo_operation",
        "b" * 64,
    )
    return PluginManifest(
        plugin_id="demo-plugin",
        name="Demo Plugin",
        version="1.2.0",
        hooks={"load": "tests.execution.worker_fixtures:plugin_hook"},
        required_permissions=("execute",),
        declared_operations=("echo",),
        runtime_requirements=("python>=3.13",),
        operations={"echo": operation},
        hook_hashes={"load": "a" * 64},
        dependency_hashes={"tests.execution": "c" * 64},
    )


def _thaw(value):
    if isinstance(value, dict) or hasattr(value, "items"):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _store(key: Ed25519PrivateKey, **kwargs: object) -> PublisherTrustStore:
    record = TrustedPublisherKey(
        "example-publisher",
        "release-2026",
        _public_bytes(key),
        ("demo-plugin",),
        **kwargs,
    )
    return PublisherTrustStore((record,))


def test_ed25519_signature_authenticates_canonical_manifest() -> None:
    key = _key()
    signed = sign_manifest(
        _manifest(),
        publisher_id="example-publisher",
        key_id="release-2026",
        private_key=key,
    )

    trust = _store(key)
    digest = trust.verify(signed)

    assert len(digest) == 64
    assert signed.signature_algorithm == "Ed25519"
    assert trust.verify(
        parse_plugin_manifest_json(SQLitePluginStateStore.serialize_manifest(signed))
    ) == digest


@pytest.mark.parametrize(
    "change",
    [
        lambda value: replace(value, plugin_id="other-plugin"),
        lambda value: replace(value, version="9.9.9"),
        lambda value: replace(value, publisher_id="other-publisher"),
        lambda value: replace(value, trust_level_request="host_approved_hash"),
        lambda value: replace(
            value,
            hooks={"load": "tests.execution.worker_fixtures:plugin_echo_operation"},
        ),
        lambda value: replace(value, hook_hashes={"load": "d" * 64}),
        lambda value: replace(value, dependency_hashes={"tests.execution": "d" * 64}),
        lambda value: replace(value, required_permissions=("configure",)),
        lambda value: replace(
            value,
            operations={
                "echo": PluginOperationDeclaration(
                    "echo",
                    "1",
                    _thaw(value.operations["echo"].input_schema),
                    {
                        "type": "object",
                        "properties": {"changed": {"type": "string"}},
                        "required": ["changed"],
                        "additionalProperties": False,
                    },
                    value.operations["echo"].callable_reference,
                    value.operations["echo"].source_sha256,
                )
            },
        ),
    ],
)
def test_manifest_field_tampering_invalidates_signature(change) -> None:
    key = _key()
    signed = sign_manifest(
        _manifest(),
        publisher_id="example-publisher",
        key_id="release-2026",
        private_key=key,
    )

    with pytest.raises(PluginSignatureError):
        _store(key).verify(change(signed))


def test_unknown_revoked_and_out_of_scope_publishers_fail_closed() -> None:
    key = _key()
    signed = sign_manifest(
        _manifest(),
        publisher_id="example-publisher",
        key_id="release-2026",
        private_key=key,
    )

    with pytest.raises(PluginSignatureError, match="not trusted"):
        PublisherTrustStore().verify(signed)
    with pytest.raises(PluginSignatureError, match="not trusted"):
        PublisherTrustStore(
            (
                TrustedPublisherKey(
                    "example-publisher",
                    "different-key",
                    _public_bytes(key),
                    ("demo-plugin",),
                ),
            )
        ).verify(signed)
    with pytest.raises(PluginSignatureError, match="revoked"):
        PublisherTrustStore(
            (
                TrustedPublisherKey(
                    "example-publisher",
                    "release-2026",
                    _public_bytes(key),
                    ("demo-plugin",),
                ),
            ),
            revoked_publishers=("example-publisher",),
        ).verify(signed)
    wrong_scope = PublisherTrustStore(
        (
            TrustedPublisherKey(
                "example-publisher",
                "release-2026",
                _public_bytes(key),
                ("another-plugin",),
            ),
        )
    )
    with pytest.raises(PluginSignatureError, match="scope"):
        wrong_scope.verify(signed)


def test_publisher_key_validity_interval_is_enforced() -> None:
    key = _key()
    signed = sign_manifest(
        _manifest(),
        publisher_id="example-publisher",
        key_id="release-2026",
        private_key=key,
    )
    expired = TrustedPublisherKey(
        "example-publisher",
        "release-2026",
        _public_bytes(key),
        ("demo-plugin",),
        not_after=datetime.now(UTC) - timedelta(seconds=1),
    )
    with pytest.raises(PluginSignatureError, match="outside its validity"):
        PublisherTrustStore((expired,)).verify(signed)


def test_key_revocation_and_overlapping_rotation() -> None:
    old_key = _key()
    next_key = _key()
    old_signed = sign_manifest(
        _manifest(),
        publisher_id="example-publisher",
        key_id="old",
        private_key=old_key,
    )
    next_signed = sign_manifest(
        _manifest(),
        publisher_id="example-publisher",
        key_id="next",
        private_key=next_key,
    )
    trust = PublisherTrustStore(
        (
            TrustedPublisherKey(
                "example-publisher", "old", _public_bytes(old_key), ("demo-plugin",)
            ),
            TrustedPublisherKey(
                "example-publisher", "next", _public_bytes(next_key), ("demo-plugin",)
            ),
        )
    )
    trust.verify(old_signed)
    trust.verify(next_signed)
    trust.revoke_key("example-publisher", "old")
    with pytest.raises(PluginSignatureError):
        trust.verify(old_signed)
    trust.verify(next_signed)



@pytest.mark.parametrize(
    ("revocation", "expected_reason"),
    [
        ("publisher", "publisher_revoked"),
        ("key", "key_revoked_or_inactive"),
    ],
)
def test_signature_verification_is_linearized_with_revocation(
    monkeypatch: pytest.MonkeyPatch,
    revocation: str,
    expected_reason: str,
) -> None:
    private_key = _key()
    signed = sign_manifest(
        _manifest(),
        publisher_id="example-publisher",
        key_id="release-2026",
        private_key=private_key,
    )
    trust = _store(private_key)
    verification_entered = Event()
    release_verification = Event()
    revocation_started = Event()
    revocation_completed = Event()
    real_public_key_type = signatures_module.Ed25519PublicKey

    class BlockingPublicKey:
        def __init__(self, public_key: object) -> None:
            self._public_key = public_key

        def verify(self, signature: bytes, data: bytes) -> None:
            verification_entered.set()
            assert release_verification.wait(timeout=5)
            self._public_key.verify(signature, data)  # type: ignore[attr-defined]

    class BlockingPublicKeyType:
        @staticmethod
        def from_public_bytes(public_key: bytes) -> BlockingPublicKey:
            return BlockingPublicKey(
                real_public_key_type.from_public_bytes(public_key)
            )

    monkeypatch.setattr(
        signatures_module,
        "Ed25519PublicKey",
        BlockingPublicKeyType,
    )

    def revoke() -> None:
        revocation_started.set()
        if revocation == "publisher":
            trust.revoke_publisher("example-publisher")
        else:
            trust.revoke_key("example-publisher", "release-2026")
        revocation_completed.set()

    with ThreadPoolExecutor(max_workers=2) as executor:
        verification = executor.submit(trust.verify, signed)
        assert verification_entered.wait(timeout=5)
        revocation_future = executor.submit(revoke)
        assert revocation_started.wait(timeout=5)
        assert not revocation_completed.wait(timeout=0.1)
        release_verification.set()
        assert verification.result(timeout=5)
        revocation_future.result(timeout=5)

    with pytest.raises(PluginSignatureError) as rejected:
        trust.verify(signed)
    assert rejected.value.reason == expected_reason


def test_malformed_signature_and_unsupported_algorithm_fail() -> None:
    key = _key()
    signed = sign_manifest(
        _manifest(),
        publisher_id="example-publisher",
        key_id="release-2026",
        private_key=key,
    )
    with pytest.raises(PluginSignatureError):
        _store(key).verify(replace(signed, signature="%%%"))
    with pytest.raises(ValueError, match="signature envelope"):
        replace(signed, signature_algorithm="RSA")


def test_signed_manifest_parser_rejects_duplicate_keys_and_non_finite_values() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        parse_plugin_manifest_json(
            '{"plugin_id":"a","plugin_id":"b","name":"x",'
            '"version":"1","hooks":{},"manifest_schema_version":1,'
            '"publisher_id":"p","key_id":"k","signature_algorithm":"Ed25519",'
            '"signature":"AA==","hook_hashes":{},"dependency_hashes":{}}'
        )
    with pytest.raises(ValueError, match="non-finite"):
        parse_plugin_manifest_json(
            '{"plugin_id":"a","name":"x","version":"1","hooks":{},'
            '"manifest_schema_version":1,"publisher_id":"p","key_id":"k",'
            '"signature_algorithm":"Ed25519","signature":"AA==",'
            '"hook_hashes":{},"dependency_hashes":{},"required_permissions":[NaN]}'
        )


def test_signed_manifest_parser_rejects_unknown_operation_fields() -> None:
    key = _key()
    signed = sign_manifest(
        _manifest(),
        publisher_id="example-publisher",
        key_id="release-2026",
        private_key=key,
    )
    payload = SQLitePluginStateStore.serialize_manifest(signed)
    raw = json.loads(payload)
    raw["operations"]["echo"]["extra"] = "ignored-by-no-one"

    with pytest.raises(ValueError, match="operation declaration fields"):
        parse_plugin_manifest_json(json.dumps(raw))


@pytest.mark.parametrize("schema_version", [True, "1", 1.0, 2])
def test_manifest_schema_version_requires_supported_integer(schema_version) -> None:
    with pytest.raises(ValueError, match="schema version"):
        PluginManifest(
            "version-test",
            "Version Test",
            "1.0.0",
            {},
            schema_version=schema_version,
        )
