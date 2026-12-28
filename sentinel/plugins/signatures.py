"""Ed25519 publisher authentication for canonical plugin manifests.

Publisher signatures authenticate manifest content. They do not grant host
permissions, ownership, approval, or permission to execute a plugin.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from threading import RLock
from typing import NoReturn

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from sentinel.plugins.manifest import PluginManifest, PluginOperationDeclaration

_DOMAIN = b"sentinel.plugin-manifest.v1\0"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


class PluginSignatureError(PermissionError):
    """Raised when a plugin publisher signature cannot be trusted."""

    def __init__(self, message: str, *, reason: str = "invalid_signature") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class TrustedPublisherKey:
    """Host-provisioned public key and exact plugin scope for one publisher."""

    publisher_id: str
    key_id: str
    public_key: bytes
    allowed_plugins: tuple[str, ...]
    active: bool = True
    revoked: bool = False
    not_before: datetime | None = None
    not_after: datetime | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.publisher_id, str)
            or not _IDENTIFIER.fullmatch(self.publisher_id)
            or not isinstance(self.key_id, str)
            or not _IDENTIFIER.fullmatch(self.key_id)
        ):
            raise ValueError("Publisher identity or key ID is invalid.")
        if not isinstance(self.public_key, bytes) or len(self.public_key) != 32:
            raise ValueError("Ed25519 publisher keys must contain 32 bytes.")
        Ed25519PublicKey.from_public_bytes(self.public_key)
        if not isinstance(self.allowed_plugins, tuple) or not self.allowed_plugins:
            raise ValueError("Publisher keys require an explicit plugin scope.")
        if not isinstance(self.active, bool) or not isinstance(self.revoked, bool):
            raise TypeError("Publisher key state must be Boolean.")
        if any(
            not isinstance(scope, str)
            or not scope
            or (scope.endswith(".*") and not _IDENTIFIER.fullmatch(scope[:-2]))
            or (not scope.endswith(".*") and not _IDENTIFIER.fullmatch(scope))
            for scope in self.allowed_plugins
        ):
            raise ValueError("Publisher plugin scope is invalid.")
        if self.not_before is not None and self.not_before.tzinfo is None:
            raise ValueError("Publisher validity timestamps must include a timezone.")
        if self.not_after is not None and self.not_after.tzinfo is None:
            raise ValueError("Publisher validity timestamps must include a timezone.")
        if (
            self.not_before is not None
            and self.not_after is not None
            and self.not_after <= self.not_before
        ):
            raise ValueError("Publisher key validity interval is invalid.")


class PublisherTrustStore:
    """Host-controlled publisher keys; manifests cannot add trust records."""

    def __init__(
        self,
        keys: tuple[TrustedPublisherKey, ...] = (),
        *,
        revoked_publishers: tuple[str, ...] = (),
    ) -> None:
        if not isinstance(keys, tuple) or not all(
            isinstance(key, TrustedPublisherKey) for key in keys
        ):
            raise TypeError("keys must be a tuple of TrustedPublisherKey values.")
        identities = [(key.publisher_id, key.key_id) for key in keys]
        if len(identities) != len(set(identities)):
            raise ValueError("Publisher key IDs must be unique per publisher.")
        if not isinstance(revoked_publishers, tuple) or any(
            not isinstance(item, str) or not _IDENTIFIER.fullmatch(item)
            for item in revoked_publishers
        ):
            raise TypeError("revoked_publishers must contain publisher IDs.")
        self._keys = {(key.publisher_id, key.key_id): key for key in keys}
        self._revoked_publishers = set(revoked_publishers)
        self._revoked_keys: set[tuple[str, str]] = set()
        self._lock = RLock()

    @contextmanager
    def authorization_guard(self) -> Iterator[None]:
        """Serialize a trust decision and its admission with publisher revocation.

        Callers must keep this guard only through verification and the
        corresponding registration or one-use permit issuance. Do not hold it
        while plugin code or a worker is executing.
        """
        with self._lock:
            yield

    def verify(self, manifest: PluginManifest) -> str:
        """Verify scope, key state, validity and signature; return payload digest."""
        publisher_id = manifest.publisher_id
        key_id = manifest.key_id
        signature = manifest.signature
        if (
            not publisher_id
            or not key_id
            or manifest.signature_algorithm != "Ed25519"
            or not signature
        ):
            raise PluginSignatureError(
                "Plugin publisher signature is invalid.",
                reason="malformed_envelope",
            )

        # Keep the lock through cryptographic verification. A revocation that
        # starts during verification must not complete before this decision.
        with self._lock:
            if publisher_id in self._revoked_publishers:
                raise PluginSignatureError(
                    "Plugin publisher trust is revoked.",
                    reason="publisher_revoked",
                )
            key_revoked = (publisher_id, key_id) in self._revoked_keys
            key = self._keys.get((publisher_id, key_id))
            if key is None or not key.active or key.revoked or key_revoked:
                reason = "unknown_key" if key is None else "key_revoked_or_inactive"
                raise PluginSignatureError(
                    "Plugin publisher key is not trusted.", reason=reason
                )
            if not any(
                manifest.plugin_id == scope
                or (
                    scope.endswith(".*")
                    and manifest.plugin_id.startswith(scope[:-1])
                )
                for scope in key.allowed_plugins
            ):
                raise PluginSignatureError(
                    "Plugin publisher key is out of scope.",
                    reason="scope_mismatch",
                )
            now = datetime.now(UTC)
            if (
                key.not_before is not None
                and now < key.not_before.astimezone(UTC)
            ) or (
                key.not_after is not None
                and now >= key.not_after.astimezone(UTC)
            ):
                raise PluginSignatureError(
                    "Plugin publisher key is outside its validity.",
                    reason="key_outside_validity",
                )
            payload = canonical_manifest_bytes(manifest)
            try:
                decoded = base64.b64decode(signature, validate=True)
                Ed25519PublicKey.from_public_bytes(key.public_key).verify(
                    decoded,
                    _DOMAIN + payload,
                )
            except (ValueError, InvalidSignature) as exc:
                raise PluginSignatureError(
                    "Plugin publisher signature is invalid.",
                    reason="invalid_signature",
                ) from exc
            return hashlib.sha256(_DOMAIN + payload).hexdigest()

    def revoke_publisher(self, publisher_id: str) -> None:
        """Revoke every configured key for one publisher in this process."""
        if not isinstance(publisher_id, str) or not _IDENTIFIER.fullmatch(publisher_id):
            raise ValueError("Publisher identity is invalid.")
        with self._lock:
            if not any(key[0] == publisher_id for key in self._keys):
                raise KeyError("Publisher is not configured.")
            self._revoked_publishers.add(publisher_id)

    def revoke_key(self, publisher_id: str, key_id: str) -> None:
        """Revoke one configured key without affecting overlapping rotation keys."""
        with self._lock:
            if (publisher_id, key_id) not in self._keys:
                raise KeyError("Publisher key is not configured.")
            self._revoked_keys.add((publisher_id, key_id))

    def audit_fingerprint(self) -> str:
        """Return a stable digest of public trust policy metadata for audit."""
        with self._lock:
            records = [
                {
                    "publisher_id": key.publisher_id,
                    "key_id": key.key_id,
                    "public_key_sha256": hashlib.sha256(key.public_key).hexdigest(),
                    "allowed_plugins": list(key.allowed_plugins),
                    "active": key.active,
                    "revoked": key.revoked
                    or (key.publisher_id, key.key_id) in self._revoked_keys,
                    "not_before": (
                        None if key.not_before is None else key.not_before.isoformat()
                    ),
                    "not_after": (
                        None if key.not_after is None else key.not_after.isoformat()
                    ),
                }
                for key in sorted(
                    self._keys.values(),
                    key=lambda item: (item.publisher_id, item.key_id),
                )
            ]
            value = {
                "keys": records,
                "revoked_publishers": sorted(self._revoked_publishers),
            }
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def key_count(self) -> int:
        with self._lock:
            return len(self._keys)

    def configured(self) -> bool:
        with self._lock:
            return bool(self._keys or self._revoked_publishers)


def canonical_manifest_bytes(manifest: PluginManifest) -> bytes:
    """Return the single canonical UTF-8 representation covered by signatures."""
    value: dict[str, object] = {
        "manifest_schema_version": manifest.schema_version,
        "plugin_id": manifest.plugin_id,
        "name": manifest.name,
        "version": manifest.version,
        "publisher_id": manifest.publisher_id,
        "key_id": manifest.key_id,
        "signature_algorithm": manifest.signature_algorithm,
        "hooks": dict(manifest.hooks),
        "hook_hashes": dict(manifest.hook_hashes),
        "dependency_hashes": dict(manifest.dependency_hashes),
        "required_permissions": list(manifest.required_permissions),
        "declared_operations": list(manifest.declared_operations),
        "runtime_requirements": list(manifest.runtime_requirements),
        "operations": {
            operation_id: {
                "version": operation.version,
                "callable_reference": operation.callable_reference,
                "source_sha256": operation.source_sha256,
                "input_schema": _plain(operation.input_schema),
                "output_schema": _plain(operation.output_schema),
            }
            for operation_id, operation in manifest.operations.items()
        },
    }
    if manifest.trust_level_request is not None:
        value["trust_level_request"] = manifest.trust_level_request
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("Plugin manifest is not canonical JSON data.") from exc


def sign_manifest(
    manifest: PluginManifest,
    *,
    publisher_id: str,
    key_id: str,
    private_key: Ed25519PrivateKey,
) -> PluginManifest:
    """Create a signed immutable manifest; private keys stay caller-owned."""
    if not isinstance(private_key, Ed25519PrivateKey):
        raise TypeError("private_key must be an Ed25519PrivateKey.")
    unsigned = replace(
        manifest,
        publisher_id=publisher_id,
        key_id=key_id,
        signature_algorithm="Ed25519",
        signature="pending",
        trust_level_request=(
            "third_party"
            if manifest.trust_level_request is None
            else manifest.trust_level_request
        ),
    )
    signature = base64.b64encode(
        private_key.sign(_DOMAIN + canonical_manifest_bytes(unsigned))
    ).decode("ascii")
    return replace(unsigned, signature=signature)


def parse_plugin_manifest_json(payload: str | bytes) -> PluginManifest:
    """Parse a manifest while rejecting duplicate keys and non-finite values."""
    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in items:
            if key in result:
                raise ValueError("Plugin manifest contains duplicate JSON keys.")
            result[key] = value
        return result

    def reject_constant(_value: str) -> NoReturn:
        raise ValueError("Plugin manifest contains a non-finite JSON value.")

    try:
        raw = json.loads(
            payload,
            object_pairs_hook=pairs,
            parse_constant=reject_constant,
        )
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
        raise ValueError("Plugin manifest JSON is invalid.") from exc
    if not isinstance(raw, dict):
        raise ValueError("Plugin manifest JSON must be an object.")
    allowed = {
        "plugin_id", "name", "version", "hooks", "required_permissions",
        "declared_operations", "runtime_requirements", "manifest_schema_version",
        "trust_level_request",
        "operations", "hook_hashes", "dependency_hashes", "publisher_id",
        "key_id", "signature_algorithm", "signature",
    }
    required = {
        "plugin_id", "name", "version", "hooks", "manifest_schema_version",
        "publisher_id", "key_id", "signature_algorithm", "signature",
        "hook_hashes", "dependency_hashes",
    }
    if set(raw) - allowed or not required.issubset(raw):
        raise ValueError("Plugin manifest fields are invalid.")
    operations_raw = raw.get("operations", {})
    if not isinstance(operations_raw, dict):
        raise ValueError("Plugin operations must be an object.")
    operations: dict[str, PluginOperationDeclaration] = {
        operation_id: _parse_operation(operation_id, operation)
        for operation_id, operation in operations_raw.items()
    }
    try:
        return PluginManifest(
            plugin_id=raw["plugin_id"],
            name=raw["name"],
            version=raw["version"],
            hooks=raw["hooks"],
            required_permissions=raw.get("required_permissions", ()),
            declared_operations=raw.get("declared_operations", ()),
            runtime_requirements=raw.get("runtime_requirements", ()),
            schema_version=raw["manifest_schema_version"],
            trust_level_request=raw.get("trust_level_request"),
            operations=operations,
            hook_hashes=raw.get("hook_hashes", {}),
            dependency_hashes=raw.get("dependency_hashes", {}),
            publisher_id=raw.get("publisher_id"),
            key_id=raw.get("key_id"),
            signature_algorithm=raw.get("signature_algorithm"),
            signature=raw.get("signature"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Plugin manifest fields are invalid.") from exc


def _parse_operation(
    operation_id: object,
    value: object,
) -> PluginOperationDeclaration:
    if not isinstance(operation_id, str) or not isinstance(value, dict):
        raise ValueError("Plugin operation declaration is invalid.")
    if set(value) != {
        "version",
        "input_schema",
        "output_schema",
        "callable_reference",
        "source_sha256",
    }:
        raise ValueError("Plugin operation declaration fields are invalid.")
    version = value.get("version")
    input_schema = value.get("input_schema")
    output_schema = value.get("output_schema")
    callable_reference = value.get("callable_reference")
    source_sha256 = value.get("source_sha256")
    if (
        not isinstance(version, str)
        or not isinstance(input_schema, dict)
        or not isinstance(output_schema, dict)
        or not isinstance(callable_reference, str)
        or not isinstance(source_sha256, str)
    ):
        raise ValueError("Plugin operation declaration is invalid.")
    return PluginOperationDeclaration(
        operation_id=operation_id,
        version=version,
        input_schema=input_schema,
        output_schema=output_schema,
        callable_reference=callable_reference,
        source_sha256=source_sha256,
    )


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value
