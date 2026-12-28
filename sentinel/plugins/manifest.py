"""Data-only plugin manifests and explicit host trust records."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.machinery import PathFinder
from pathlib import Path
from threading import RLock
from types import MappingProxyType

from jsonschema import Draft202012Validator

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_HOOKS = frozenset({"load", "enable", "disable", "unload"})


@dataclass(frozen=True, slots=True)
class PluginOperationDeclaration:
    """Data-only operation name/version and strict JSON input/output schemas."""

    operation_id: str
    version: str
    input_schema: Mapping[str, object]
    output_schema: Mapping[str, object]
    callable_reference: str = ""
    source_sha256: str = ""

    def __post_init__(self) -> None:
        if not _IDENTIFIER.fullmatch(self.operation_id) or not _IDENTIFIER.fullmatch(
            self.version
        ):
            raise ValueError("Plugin operation identity is invalid.")
        input_schema = _canonical_schema(self.input_schema, root_object=True)
        output_schema = _canonical_schema(self.output_schema, root_object=False)
        if bool(self.callable_reference) != bool(self.source_sha256):
            raise ValueError("Operation callable and source hash must be paired.")
        if self.callable_reference and (
            not valid_callable_reference(self.callable_reference)
            or not re.fullmatch(r"[0-9a-f]{64}", self.source_sha256)
        ):
            raise ValueError("Operation executable binding is invalid.")
        object.__setattr__(self, "input_schema", _freeze_schema(input_schema))
        object.__setattr__(self, "output_schema", _freeze_schema(output_schema))


@dataclass(frozen=True, slots=True)
class TrustedPluginOperation:
    """Host-pinned callback and schemas for one explicitly trusted operation."""

    operation_id: str
    version: str
    callable_reference: str
    source_sha256: str
    input_schema: Mapping[str, object]
    output_schema: Mapping[str, object]

    def __post_init__(self) -> None:
        declaration = PluginOperationDeclaration(
            self.operation_id,
            self.version,
            self.input_schema,
            self.output_schema,
        )
        if not valid_callable_reference(self.callable_reference):
            raise ValueError("Trusted operation callable is invalid.")
        if not re.fullmatch(r"[0-9a-f]{64}", self.source_sha256):
            raise ValueError("Trusted operation hash must be lowercase SHA-256.")
        object.__setattr__(self, "input_schema", declaration.input_schema)
        object.__setattr__(self, "output_schema", declaration.output_schema)


@dataclass(frozen=True, slots=True)
class PluginManifest:
    """Validated, non-executable metadata submitted for trusted registration.

    Permission declarations describe requests only. They never grant access.
    Trust is supplied separately by host configuration.
    """

    plugin_id: str
    name: str
    version: str
    hooks: Mapping[str, str]
    required_permissions: tuple[str, ...] = ()
    declared_operations: tuple[str, ...] = ()
    runtime_requirements: tuple[str, ...] = ()
    schema_version: int = 1
    operations: Mapping[str, PluginOperationDeclaration] = field(default_factory=dict)
    hook_hashes: Mapping[str, str] = field(default_factory=dict)
    dependency_hashes: Mapping[str, str] = field(default_factory=dict)
    publisher_id: str | None = None
    key_id: str | None = None
    signature_algorithm: str | None = None
    signature: str | None = field(default=None, repr=False)
    trust_level_request: str | None = None

    def __post_init__(self) -> None:
        if not _IDENTIFIER.fullmatch(self.plugin_id):
            raise ValueError("plugin_id must be a stable identifier.")
        if (
            not isinstance(self.name, str)
            or not self.name.strip()
            or len(self.name) > 128
        ):
            raise ValueError("name must contain between 1 and 128 characters.")
        if not _IDENTIFIER.fullmatch(self.version):
            raise ValueError("version must be a stable identifier.")
        if (
            isinstance(self.schema_version, bool)
            or not isinstance(self.schema_version, int)
            or self.schema_version != 1
        ):
            raise ValueError("Unsupported plugin manifest schema version.")
        if (
            self.trust_level_request is not None
            and (
                not isinstance(self.trust_level_request, str)
                or not self.trust_level_request
                or len(self.trust_level_request) > 64
                or not _IDENTIFIER.fullmatch(self.trust_level_request)
            )
        ):
            raise ValueError("Plugin trust-level request is invalid.")
        if not isinstance(self.hooks, Mapping):
            raise TypeError("hooks must be a mapping.")
        hooks = dict(self.hooks)
        if any(
            hook not in _HOOKS or not isinstance(reference, str)
            or not valid_callable_reference(reference)
            for hook, reference in hooks.items()
        ):
            raise ValueError("Manifest contains an invalid lifecycle hook.")
        if not isinstance(self.required_permissions, (tuple, list)):
            raise TypeError("required_permissions must be a sequence.")
        permissions = tuple(self.required_permissions)
        if any(not isinstance(item, str) or not item for item in permissions):
            raise ValueError("required_permissions must contain non-empty strings.")
        if not isinstance(self.declared_operations, (tuple, list)):
            raise TypeError("declared_operations must be a sequence.")
        if not isinstance(self.runtime_requirements, (tuple, list)):
            raise TypeError("runtime_requirements must be a sequence.")
        if not isinstance(self.operations, Mapping):
            raise TypeError("operations must be a mapping.")
        if not isinstance(self.hook_hashes, Mapping):
            raise TypeError("hook_hashes must be a mapping.")
        if not isinstance(self.dependency_hashes, Mapping):
            raise TypeError("dependency_hashes must be a mapping.")
        operations = tuple(self.declared_operations)
        requirements = tuple(self.runtime_requirements)
        if any(not isinstance(item, str) or not item for item in operations):
            raise ValueError("declared_operations must contain non-empty strings.")
        if any(not isinstance(item, str) or not item for item in requirements):
            raise ValueError("runtime_requirements must contain non-empty strings.")
        plugin_operations = dict(self.operations)
        if any(
            operation_id != declaration.operation_id
            or not isinstance(declaration, PluginOperationDeclaration)
            for operation_id, declaration in plugin_operations.items()
        ):
            raise ValueError("Plugin operation declarations are invalid.")
        if plugin_operations and set(operations) != set(plugin_operations):
            raise ValueError(
                "Declared operation names must match typed operation declarations."
            )
        hook_hashes = dict(self.hook_hashes)
        dependency_hashes = dict(self.dependency_hashes)
        if hook_hashes and (
            set(hook_hashes) != set(hooks)
            or any(
                hook not in _HOOKS
                or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                for hook, digest in hook_hashes.items()
            )
        ):
            raise ValueError("Manifest hook hashes are invalid.")
        if any(
            not isinstance(module, str)
            or not _MODULE.fullmatch(module)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for module, digest in dependency_hashes.items()
        ):
            raise ValueError("Manifest dependency hashes are invalid.")
        signature_values = (
            self.publisher_id,
            self.key_id,
            self.signature_algorithm,
            self.signature,
        )
        if any(value is not None for value in signature_values):
            if (
                any(
                    not isinstance(value, str) or not value
                    for value in signature_values
                )
                or not _IDENTIFIER.fullmatch(self.publisher_id or "")
                or not _IDENTIFIER.fullmatch(self.key_id or "")
                or self.signature_algorithm != "Ed25519"
                or not hook_hashes
            ):
                raise ValueError("Manifest signature envelope is incomplete.")
            if any(
                not declaration.callable_reference or not declaration.source_sha256
                for declaration in plugin_operations.values()
            ):
                raise ValueError("Signed operations require executable bindings.")
        object.__setattr__(self, "hooks", MappingProxyType(hooks))
        object.__setattr__(self, "required_permissions", permissions)
        object.__setattr__(self, "declared_operations", operations)
        object.__setattr__(self, "runtime_requirements", requirements)
        object.__setattr__(self, "hook_hashes", MappingProxyType(hook_hashes))
        object.__setattr__(
            self, "dependency_hashes", MappingProxyType(dependency_hashes)
        )
        object.__setattr__(
            self,
            "operations",
            MappingProxyType(plugin_operations),
        )


@dataclass(frozen=True, slots=True)
class TrustedPluginRecord:
    """Out-of-band host trust for one exact plugin version and hook set."""

    plugin_id: str
    version: str
    hook_references: Mapping[str, str]
    hook_hashes: Mapping[str, str]
    dependency_hashes: Mapping[str, str] = field(default_factory=dict)
    operations: Mapping[str, TrustedPluginOperation] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            not _IDENTIFIER.fullmatch(self.plugin_id)
            or not _IDENTIFIER.fullmatch(self.version)
        ):
            raise ValueError("Trusted plugin identity is invalid.")
        references = dict(self.hook_references)
        values = dict(self.hook_hashes)
        if not isinstance(self.dependency_hashes, Mapping):
            raise TypeError("dependency_hashes must be a mapping.")
        dependency_hashes = dict(self.dependency_hashes)
        if not isinstance(self.operations, Mapping):
            raise TypeError("operations must be a mapping.")
        operations = dict(self.operations)
        if not references or set(references) != set(values) or any(
            hook not in _HOOKS or not valid_callable_reference(reference)
            for hook, reference in references.items()
        ) or any(
            not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for digest in values.values()
        ):
            raise ValueError("Trusted hook hashes must be lowercase SHA-256 values.")
        if any(
            not _MODULE.fullmatch(module)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for module, digest in dependency_hashes.items()
        ):
            raise ValueError("Trusted dependency hashes are invalid.")
        for module in dependency_hashes:
            parts = module.split(".")
            unpinned_parents = any(
                ".".join(parts[:index]) not in dependency_hashes
                for index in range(1, len(parts))
            )
            if unpinned_parents:
                raise ValueError(
                    "Pinned dependencies must also pin every parent package."
                )
        if any(
            operation_id != operation.operation_id
            or not isinstance(operation, TrustedPluginOperation)
            for operation_id, operation in operations.items()
        ):
            raise ValueError("Trusted plugin operations are invalid.")
        object.__setattr__(self, "hook_references", MappingProxyType(references))
        object.__setattr__(self, "hook_hashes", MappingProxyType(values))
        object.__setattr__(
            self,
            "dependency_hashes",
            MappingProxyType(dependency_hashes),
        )
        object.__setattr__(self, "operations", MappingProxyType(operations))


class PluginTrustStore:
    """Host-owned trust registry; it is never populated by plugin manifests."""

    def __init__(
        self,
        records: tuple[TrustedPluginRecord, ...] = (),
        *,
        revoked: tuple[tuple[str, str], ...] = (),
    ) -> None:
        if not isinstance(records, tuple) or not all(
            isinstance(record, TrustedPluginRecord) for record in records
        ):
            raise TypeError("records must be a tuple of TrustedPluginRecord values.")
        keys = [(record.plugin_id, record.version) for record in records]
        if len(keys) != len(set(keys)):
            raise ValueError("Trusted plugin identities must be unique.")
        self._records = {
            (record.plugin_id, record.version): record for record in records
        }
        self._lock = RLock()
        self._revoked = set(revoked)
        if any(
            not isinstance(plugin_id, str)
            or not _IDENTIFIER.fullmatch(plugin_id)
            or not isinstance(version, str)
            or not _IDENTIFIER.fullmatch(version)
            for plugin_id, version in self._revoked
        ):
            raise ValueError("Revoked plugin identities are invalid.")

    def verify(self, manifest: PluginManifest) -> dict[str, str]:
        key = (manifest.plugin_id, manifest.version)
        with self._lock:
            if key in self._revoked:
                raise PermissionError("Plugin trust has been revoked.")
            record = self._records.get(key)
            if record is None:
                if not manifest.signature or not manifest.hook_hashes:
                    raise PermissionError("Plugin version is not explicitly trusted.")
                if set(manifest.hooks) != set(manifest.hook_hashes):
                    raise PermissionError("Signed plugin hook hashes are incomplete.")
                for hook, reference in manifest.hooks.items():
                    if (
                        hash_module_source(reference.partition(":")[0])
                        != manifest.hook_hashes[hook]
                    ):
                        raise PermissionError(
                            "Plugin source does not match signed content."
                        )
                for declaration in manifest.operations.values():
                    if (
                        not declaration.callable_reference
                        or hash_module_source(
                            declaration.callable_reference.partition(":")[0]
                        ) != declaration.source_sha256
                    ):
                        raise PermissionError(
                            "Plugin operation does not match signed content."
                        )
                return dict(manifest.hook_hashes)
            if set(manifest.hooks) != set(record.hook_hashes):
                raise PermissionError(
                    "Manifest hooks do not match trusted registration."
                )
            if dict(manifest.hooks) != dict(record.hook_references):
                raise PermissionError(
                    "Manifest entry points do not match trusted registration."
                )
            if set(manifest.operations) != set(record.operations):
                raise PermissionError(
                    "Manifest operations do not match host trust."
                )
            for operation_id, declaration in manifest.operations.items():
                trusted = record.operations[operation_id]
                if (
                    declaration.version != trusted.version
                    or _schema_json(declaration.input_schema)
                    != _schema_json(trusted.input_schema)
                    or _schema_json(declaration.output_schema)
                    != _schema_json(trusted.output_schema)
                    or (
                        declaration.callable_reference
                        and declaration.callable_reference
                        != trusted.callable_reference
                    )
                    or (
                        declaration.source_sha256
                        and declaration.source_sha256 != trusted.source_sha256
                    )
                    or hash_module_source(
                        trusted.callable_reference.partition(":")[0]
                    )
                    != trusted.source_sha256
                ):
                    raise PermissionError(
                        "Plugin operation does not match trusted content."
                    )
            actual: dict[str, str] = {}
            if manifest.hook_hashes and dict(manifest.hook_hashes) != dict(
                record.hook_hashes
            ):
                raise PermissionError("Manifest hook hashes do not match host trust.")
            if manifest.dependency_hashes and dict(manifest.dependency_hashes) != dict(
                record.dependency_hashes
            ):
                raise PermissionError(
                    "Manifest dependency hashes do not match host trust."
                )
            for hook, reference in manifest.hooks.items():
                digest = hash_module_source(reference.partition(":")[0])
                if digest != record.hook_hashes[hook]:
                    raise PermissionError(
                        "Plugin source does not match trusted content."
                    )
                actual[hook] = digest
            return actual

    def expected_hashes(self, manifest: PluginManifest) -> dict[str, str]:
        """Return policy-bound expected hashes without executing or verifying code."""
        with self._lock:
            record = self._records.get((manifest.plugin_id, manifest.version))
            if record is None or dict(manifest.hooks) != dict(record.hook_references):
                if record is None and manifest.signature:
                    return dict(manifest.hook_hashes)
                return {}
            return dict(record.hook_hashes)

    def verify_dependencies(self, manifest: PluginManifest) -> dict[str, str]:
        """Verify explicitly pinned Python source dependencies without imports."""
        key = (manifest.plugin_id, manifest.version)
        with self._lock:
            if key in self._revoked:
                raise PermissionError("Plugin trust has been revoked.")
            record = self._records.get(key)
            if record is None:
                if not manifest.signature:
                    raise PermissionError("Plugin version is not explicitly trusted.")
                hashes = dict(manifest.dependency_hashes)
            else:
                if dict(manifest.hooks) != dict(record.hook_references):
                    raise PermissionError("Plugin version is not explicitly trusted.")
                hashes = dict(record.dependency_hashes)
            for module, expected in hashes.items():
                if hash_module_source(module) != expected:
                    raise PermissionError(
                        "Plugin dependency does not match trusted content."
                    )
            return hashes

    def expected_dependencies(self, manifest: PluginManifest) -> dict[str, str]:
        """Return the host-pinned dependency set for policy binding."""
        with self._lock:
            record = self._records.get((manifest.plugin_id, manifest.version))
            if record is None:
                return dict(manifest.dependency_hashes) if manifest.signature else {}
            if dict(manifest.hooks) != dict(record.hook_references):
                return {}
            return dict(record.dependency_hashes)

    def expected_operations(
        self,
        manifest: PluginManifest,
    ) -> dict[str, dict[str, str]]:
        """Return host-pinned operation identities and hashes for policy binding."""
        with self._lock:
            record = self._records.get((manifest.plugin_id, manifest.version))
            if record is None:
                if not manifest.signature:
                    return {}
                return {
                    operation_id: {
                        "version": operation.version,
                        "callable_reference": operation.callable_reference,
                        "source_sha256": operation.source_sha256,
                    }
                    for operation_id, operation in manifest.operations.items()
                }
            if set(manifest.operations) != set(record.operations):
                return {}
            return {
                operation_id: {
                    "version": operation.version,
                    "callable_reference": operation.callable_reference,
                    "source_sha256": operation.source_sha256,
                }
                for operation_id, operation in record.operations.items()
            }

    def operation(
        self,
        manifest: PluginManifest,
        operation_id: str,
    ) -> TrustedPluginOperation:
        with self._lock:
            key = (manifest.plugin_id, manifest.version)
            if key in self._revoked:
                raise PermissionError("Plugin trust has been revoked.")
            record = self._records.get(key)
            if record is None:
                declaration = manifest.operations.get(operation_id)
                if not manifest.signature or declaration is None:
                    raise PermissionError("Plugin version is not explicitly trusted.")
                if (
                    not declaration.callable_reference
                    or hash_module_source(
                        declaration.callable_reference.partition(":")[0]
                    ) != declaration.source_sha256
                ):
                    raise PermissionError("Plugin operation source is not trusted.")
                return TrustedPluginOperation(
                    declaration.operation_id,
                    declaration.version,
                    declaration.callable_reference,
                    declaration.source_sha256,
                    declaration.input_schema,
                    declaration.output_schema,
                )
            trusted = record.operations.get(operation_id)
            declaration = manifest.operations.get(operation_id)
            if trusted is None or declaration is None:
                raise PermissionError("Plugin operation is not registered.")
            if (
                trusted.version != declaration.version
                or _schema_json(trusted.input_schema)
                != _schema_json(declaration.input_schema)
                or _schema_json(trusted.output_schema)
                != _schema_json(declaration.output_schema)
            ):
                raise PermissionError("Plugin operation trust does not match.")
            if hash_module_source(
                trusted.callable_reference.partition(":")[0]
            ) != trusted.source_sha256:
                raise PermissionError("Plugin operation source is not trusted.")
            return trusted

    def revoke(self, plugin_id: str, version: str) -> None:
        with self._lock:
            if (
                not isinstance(plugin_id, str)
                or not _IDENTIFIER.fullmatch(plugin_id)
                or not isinstance(version, str)
                or not _IDENTIFIER.fullmatch(version)
            ):
                raise ValueError("Plugin identity is invalid.")
            self._revoked.add((plugin_id, version))

    def is_revoked(self, plugin_id: str, version: str) -> bool:
        with self._lock:
            return (plugin_id, version) in self._revoked

    def counts(self) -> tuple[int, int]:
        """Return trusted and revoked version counts without exposing records."""
        with self._lock:
            return len(self._records), len(self._revoked)

    @contextmanager
    def execution_guard(self, manifest: PluginManifest) -> Iterator[dict[str, str]]:
        """Linearize trust revocation after any currently admitted hook."""
        with self._lock:
            yield self.verify(manifest)


def valid_callable_reference(reference: str) -> bool:
    if not isinstance(reference, str) or reference.count(":") != 1:
        return False
    module, _, qualified = reference.partition(":")
    return bool(
        _MODULE.fullmatch(module)
        and qualified
        and all(_IDENTIFIER.fullmatch(part) for part in qualified.split("."))
    )


def _canonical_schema(
    schema: Mapping[str, object],
    *,
    root_object: bool,
) -> dict[str, object]:
    if not isinstance(schema, Mapping):
        raise TypeError("operation schemas must be mappings.")
    try:
        encoded = json.dumps(
            dict(schema), sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        if len(encoded.encode("utf-8")) > 65_536:
            raise ValueError("operation schema exceeds 64 KiB.")
        value = json.loads(encoded)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("operation schema must be finite JSON data.") from exc
    if not isinstance(value, dict):
        raise ValueError("operation schema root must be an object.")
    if root_object and value.get("type") != "object":
        raise ValueError("operation input schema root must have type object.")
    _check_strict_schema(value)
    Draft202012Validator.check_schema(value)
    return value


def _check_strict_schema(value: object) -> None:
    if isinstance(value, dict):
        reference = value.get("$ref")
        if reference is not None and (
            not isinstance(reference, str) or not reference.startswith("#/")
        ):
            raise ValueError("operation schemas may use only local JSON references.")
        object_type = value.get("type") == "object" or "properties" in value
        if object_type and value.get("additionalProperties") is not False:
            raise ValueError(
                "every object in an operation schema must reject additional properties."
            )
        for item in value.values():
            _check_strict_schema(item)
    elif isinstance(value, list):
        for item in value:
            _check_strict_schema(item)


def _freeze_schema(value: object) -> object:
    if isinstance(value, dict):
        return MappingProxyType(
            {key: _freeze_schema(item) for key, item in value.items()}
        )
    if isinstance(value, list):
        return tuple(_freeze_schema(item) for item in value)
    return value


def _thaw_schema(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _thaw_schema(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_schema(item) for item in value]
    return value


def _schema_json(value: Mapping[str, object]) -> str:
    return json.dumps(
        _thaw_schema(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def hash_module_source(module_name: str) -> str:
    """Resolve module source without importing it, then hash its exact bytes."""
    if not _MODULE.fullmatch(module_name):
        raise ValueError("Plugin module name is invalid.")
    search_path = [str(Path(item or ".").resolve()) for item in sys.path]
    spec = None
    parts = module_name.split(".")
    for index, _part in enumerate(parts):
        fullname = ".".join(parts[: index + 1])
        spec = PathFinder.find_spec(fullname, search_path)
        if spec is None:
            raise ValueError("Plugin module source was not found.")
        if index < len(parts) - 1:
            locations = spec.submodule_search_locations
            if locations is None:
                raise ValueError("Plugin module parent is not a package.")
            search_path = list(locations)
    if spec is None or spec.origin is None or not spec.origin.endswith(".py"):
        raise ValueError("Plugin entry point must be Python source.")
    path = Path(spec.origin)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Plugin source must be a regular non-symlink file.")
    return hashlib.sha256(path.read_bytes()).hexdigest()
