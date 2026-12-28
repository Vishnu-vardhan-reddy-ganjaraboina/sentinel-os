# Plugin subsystem

## Purpose

The plugin subsystem provides plugin metadata, registration, lookup, and lifecycle management. `SentinelPlugin` implements the states REGISTERED, LOADED, ENABLED, DISABLED, and UNLOADED. `PluginRegistry`, `PluginManager`, and `PluginService` expose the legacy trusted in-process lifecycle API.

## Lifecycle and extension hooks

The legacy plugin object manages lifecycle transitions; it does not by itself provide a security boundary for arbitrary plugin code. `PluginLoader` and the plugin interfaces provide extension points.

`IsolatedPlugin` is a proxy that can dispatch explicitly configured, importable lifecycle hooks through `IsolatedWorker`. It requires a registered owner identity and an `ActionPolicy`, and it uses the same policy object as the worker. The worker's isolation is process separation, not a filesystem or network sandbox.

## Secure runtime

`SecurePluginRuntimeService` provides authenticated, policy-controlled plugin lifecycle operations. It combines the security service, ActionPolicy, identity, approvals, and isolated plugin lifecycle. Callers should use this path for production lifecycle operations rather than relying on the legacy callback API.

### Publisher signatures and host trust

The secure runtime supports two observable trust classifications:

- `publisher_authenticated`: an Ed25519 signature verifies against a
  host-configured, in-scope publisher key, and the signed executable hashes
  match the source bytes used by the worker.
- `host_approved_hash`: the legacy compatibility path, where host configuration
  pins one exact plugin ID/version, entrypoint set and source hashes. This is
  host approval plus integrity checking; it does not authenticate a publisher.

Publisher keys are configured under `plugins.trusted_publishers`. Configuration
contains public keys only: a publisher ID, key ID, base64-encoded 32-byte
Ed25519 public key and explicit plugin scopes. Private signing keys must not be
stored in plugin configuration. Overlapping active key IDs support controlled
rotation; key or publisher revocation is explicit. Optional validity values
must be timezone-qualified ISO-8601 timestamps. There is no trust-on-first-use.
Runtime records a trust-policy fingerprint in the audit log when publisher
trust is loaded.

The signature covers the UTF-8 JSON payload emitted by
`canonical_manifest_bytes`: sorted keys, compact separators, strict finite JSON,
and all manifest identity, entrypoint, source/dependency hash, operation/schema,
permission declaration, runtime requirement, and `trust_level_request` fields.
That field is a publisher-authenticated request only; the host ignores it when
assigning trust, ownership, permissions, or execution rights. The
signature itself is excluded; publisher ID, key ID and algorithm are included.
The signed bytes are `sentinel.plugin-manifest.v1\0` followed by that canonical
payload, and the Ed25519 signature is standard base64. The JSON parser rejects
duplicate keys. Verification runs before registration and restoration, and is
repeated before lifecycle and typed-operation dispatch. The one-use dispatch
permit and worker ActionPolicy action bind the publisher IDs and manifest
digest. Signature verification and publisher/key revocation are serialized by
the publisher trust-store lock, including the cryptographic verification step.
Registration and restoration hold a short authorization guard through their
admission commit; typed-operation and lifecycle dispatch hold it through
one-use permit issuance. The guard is released before worker code executes.
The global nested lock order is `PluginTrustStore` then `PublisherTrustStore`.
Registration, restoration, lifecycle dispatch and typed-operation admission
follow this order. Registration and restoration perform an initial signature
check before host source-trust lookups, then repeat verification under the
publisher authorization guard while the plugin-trust guard is held. No path may
acquire the plugin-trust guard while holding the publisher authorization guard.
A permit issued before revocation obtains the guard is treated as already
admitted work and may finish; after a publisher/key revocation call completes,
no later verification or permit issuance can rely on that revoked trust state.

For the current Python format, strings are emitted as UTF-8 with
`ensure_ascii=False`; Unicode is not normalized, so canonically equivalent
Unicode sequences remain distinct signed values. Object keys are sorted using
Python string ordering (Unicode code-point order), and separators are `,` and
`:` with no added whitespace. Arrays retain their declared order. Null and
Boolean values use JSON `null`, `true`, and `false`. Integers use Python's
decimal JSON representation; finite floats use the Python JSON encoder's
shortest round-trip representation, so `1` and `1.0` remain distinct and
negative zero is retained as `-0.0`. NaN and infinities are rejected. For
historical schema-version-1 records without `trust_level_request`, that absent
field remains absent from the verified payload; newly signed manifests include
the request (defaulting to `third_party`).

These rules describe this implementation but do not make Python's JSON encoder
a language-neutral canonical JSON standard. Independent publisher tooling must
match these encoding details exactly and should use cross-implementation
conformance vectors before signing. The current signature format is retained
for compatibility. Moving to a standard such as RFC 8785 would require an
explicit versioned format/domain migration and is not performed here.

A valid signature authenticates the signing key’s statement about the manifest.
It does not prove the code is safe, grant permissions, establish ownership,
replace approval, or replace ActionPolicy. Manifests cannot add publisher trust
or grant declared permissions. The legacy `plugins.trusted_plugins` path stays
host-approved and is never silently upgraded to signed status.

Example host configuration (the public key is illustrative):

```yaml
plugins:
  trusted_publishers:
    - publisher_id: example-vendor
      key_id: release-2026
      public_key: "BASE64_ED25519_PUBLIC_KEY"
      allowed_plugins: [calendar]
      active: true
      revoked: false
      not_before: "2026-01-01T00:00:00Z"
      not_after: "2027-01-01T00:00:00Z"
  revoked_publishers: []
  trusted_plugins: []  # Legacy host-pinned records only.
  revoked_plugins: []
```

The registration path checks signed source hashes without importing plugin
code. The worker rereads entry-module bytes, checks the signed digest and
executes those same bytes. Package initializers are not executed by this
verified entry-point loader. Explicitly pinned dependency modules are checked
when loaded. Dynamic/unpinned imports, package resources, native extensions and
external executables remain outside this source-integrity boundary.

Lifecycle transitions are serialized against one another by durable
compare-and-swap state changes. Operation admission checks that the persisted
plugin state is enabled at the same transactionally ordered boundary as
revocation. A disable or revocation ordered after successful admission does
not forcibly terminate that already admitted synchronous operation; subsequent
admissions are denied. Registration metadata and revocations persist in a separate
SQLite database (`plugins.database_path`, defaulting to
`data/sentinel-plugins.sqlite3` in production). Startup revalidates records
against current host trust, skips revoked plugins, and restores accepted
plugins inactive as `REGISTERED`; lifecycle hooks are never replayed.
Interrupted transitions are marked `recovery_required`. The database is not a
tamper-evident audit log; filesystem access to it is security-sensitive.
Runtime revocation blocks new admissions and survives restart. An already
admitted synchronous lifecycle hook or typed operation may finish; revocation
does not forcibly interrupt an already admitted worker. Typed operations are dispatched through a
host-pinned callable reference, ActionPolicy admission, one-use worker permit,
dependency checks and an isolated worker request. A plugin operation receives
only schema-validated JSON keyword arguments and its JSON result is checked
against the host-trusted output schema. Workflow and scheduled workflow steps
can reference a registered plugin operation by plugin ID/version and operation
ID/version; each run performs fresh owner, enabled-state, version, policy,
approval, trust and revocation checks through the same dispatcher. Workflow
cancellation is passed to the worker and terminates its process when observed;
the resulting run is marked uncertain if execution may already have caused an
external side effect. Publisher signatures are supported; package installation
is not provided.

Operation declarations are data-only and cannot grant permissions. A signed
manifest supplies publisher-authenticated executable metadata; the legacy
host-approved path supplies it from the host trust record. The ActionPolicy
must separately permit the exact plugin operation and worker action, and any
approval is bound to the canonical arguments. There is no arbitrary
Python-method or manifest-selected callable fallback.

## Limitations

The secure runtime does not turn arbitrary third-party code into a fully sandboxed process. Worker environment restrictions reduce inherited environment disclosure, but the child generally runs with the same OS account permissions unless an external OS isolation mechanism is configured. The isolated-plugin path requires an explicit host trust record and ActionPolicy admission; it must not be used to run unverified code. Review hook modules, dependencies, and permissions before enabling a plugin. Dependency hashes cover only explicitly pinned Python source modules loaded through the verified source loader. They do not constrain arbitrary dynamic imports, unpinned imports, package resources or data files, native extensions, or external executables. Filesystem replacement outside the verified source loader remains a host deployment concern. Typed operations and secure Workflow/Scheduler routing are implemented through explicit host-trusted operation declarations; model-proposed plugin submission and arbitrary callable dispatch are not exposed. Legacy in-process plugin APIs remain trusted-code interfaces and execute with host process privileges.
