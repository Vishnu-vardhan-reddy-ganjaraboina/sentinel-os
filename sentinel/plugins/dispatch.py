"""One-use permits for the private isolated-plugin worker adapter."""

from __future__ import annotations

from threading import Lock

from sentinel.security.action_policy import ActionOrigin
from sentinel.security.identity import SecurityIdentity

_PERMIT_FACTORY = object()


class PluginHookPermit:
    """Opaque dispatch proof; instances are created by the authority only."""

    __slots__ = (
        "identity_id",
        "plugin_id",
        "version",
        "hook",
        "reference",
        "digest",
        "origin",
        "publisher_id",
        "key_id",
        "manifest_digest",
    )

    def __init__(
        self,
        factory: object,
        *,
        identity_id: str,
        plugin_id: str,
        version: str,
        hook: str,
        reference: str,
        digest: str | None,
        origin: ActionOrigin,
        publisher_id: str | None = None,
        key_id: str | None = None,
        manifest_digest: str | None = None,
    ) -> None:
        if factory is not _PERMIT_FACTORY:
            raise TypeError("PluginHookPermit values cannot be constructed directly.")
        self.identity_id = identity_id
        self.plugin_id = plugin_id
        self.version = version
        self.hook = hook
        self.reference = reference
        self.digest = digest
        self.origin = origin
        self.publisher_id = publisher_id
        self.key_id = key_id
        self.manifest_digest = manifest_digest


class PluginDispatchAuthority:
    """Creates separate issuer and consumer handles for one worker service."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._issued: dict[int, tuple[PluginHookPermit, tuple[object, ...]]] = {}

    def issuer(self) -> PluginDispatchIssuer:
        return PluginDispatchIssuer(self)

    def consumer(self) -> PluginDispatchConsumer:
        return PluginDispatchConsumer(self)

    def _issue(
        self,
        *,
        identity: SecurityIdentity,
        plugin_id: str,
        version: str,
        hook: str,
        reference: str,
        digest: str | None,
        origin: ActionOrigin,
        publisher_id: str | None,
        key_id: str | None,
        manifest_digest: str | None,
    ) -> PluginHookPermit:
        permit = PluginHookPermit(
            _PERMIT_FACTORY,
            identity_id=identity.id,
            plugin_id=plugin_id,
            version=version,
            hook=hook,
            reference=reference,
            digest=digest,
            origin=origin,
            publisher_id=publisher_id,
            key_id=key_id,
            manifest_digest=manifest_digest,
        )
        claims: tuple[object, ...] = (
            identity.id,
            plugin_id,
            version,
            hook,
            reference,
            digest,
            origin,
            publisher_id,
            key_id,
            manifest_digest,
        )
        with self._lock:
            self._issued[id(permit)] = (permit, claims)
        return permit

    def _consume(
        self,
        permit: PluginHookPermit,
        *,
        identity: SecurityIdentity,
        plugin_id: str,
        version: str,
        hook: str,
        reference: str,
        digest: str | None,
        origin: ActionOrigin,
        publisher_id: str | None,
        key_id: str | None,
        manifest_digest: str | None,
    ) -> None:
        with self._lock:
            issued = self._issued.pop(id(permit), None)
        actual: tuple[object, ...] = (
            identity.id,
            plugin_id,
            version,
            hook,
            reference,
            digest,
            origin,
            publisher_id,
            key_id,
            manifest_digest,
        )
        if issued is None or issued[0] is not permit or issued[1] != actual:
            raise PermissionError("Plugin worker dispatch permit is invalid or spent.")


class PluginDispatchIssuer:
    """Capability held by the secure plugin lifecycle service and proxy."""

    __slots__ = ("__authority",)

    def __init__(self, authority: PluginDispatchAuthority) -> None:
        self.__authority = authority

    def issue(
        self,
        *,
        identity: SecurityIdentity,
        plugin_id: str,
        version: str,
        hook: str,
        reference: str,
        digest: str | None,
        origin: ActionOrigin,
        publisher_id: str | None = None,
        key_id: str | None = None,
        manifest_digest: str | None = None,
    ) -> PluginHookPermit:
        return self.__authority._issue(
            identity=identity,
            plugin_id=plugin_id,
            version=version,
            hook=hook,
            reference=reference,
            digest=digest,
            origin=origin,
            publisher_id=publisher_id,
            key_id=key_id,
            manifest_digest=manifest_digest,
        )


class PluginDispatchConsumer:
    """Capability held only by the worker's private plugin adapter."""

    __slots__ = ("__authority",)

    def __init__(self, authority: PluginDispatchAuthority) -> None:
        self.__authority = authority

    def consume(
        self,
        permit: PluginHookPermit,
        *,
        identity: SecurityIdentity,
        plugin_id: str,
        version: str,
        hook: str,
        reference: str,
        digest: str | None,
        origin: ActionOrigin,
        publisher_id: str | None = None,
        key_id: str | None = None,
        manifest_digest: str | None = None,
    ) -> None:
        self.__authority._consume(
            permit,
            identity=identity,
            plugin_id=plugin_id,
            version=version,
            hook=hook,
            reference=reference,
            digest=digest,
            origin=origin,
            publisher_id=publisher_id,
            key_id=key_id,
            manifest_digest=manifest_digest,
        )
