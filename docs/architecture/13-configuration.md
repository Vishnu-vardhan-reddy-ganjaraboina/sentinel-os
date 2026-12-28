# Configuration subsystem

## Purpose

The configuration subsystem loads YAML settings and exposes validated, read-only snapshots to the rest of Sentinel. `sentinel.infrastructure.configuration.Configuration` owns parsing and validation; `sentinel.boot.configuration.BootConfiguration` adapts it for boot.

## Loading and safety

- YAML is loaded with a `SafeLoader` derivative; arbitrary Python object construction is not enabled.
- Duplicate mapping keys are rejected.
- Input is bounded to 1 MiB, 64 nested container levels, and 100,000 YAML parser events. Cyclic container graphs are rejected.
- The document root must be a mapping. Invalid UTF-8 and malformed YAML raise `ConfigurationError`.
- Loaded and returned values are deep-copied so callers cannot mutate internal configuration through returned objects.

## Access

Use dot-separated paths with `get(key, default)`, `exists(key)`, and `as_dict()`. `exists()` distinguishes a missing key from a key explicitly set to `null`.

## Validated settings

Validation currently covers the Control Plane TLS and authentication structure, Knowledge backend and embedding provider settings, and Storage settings. Authentication requires TLS. TLS requires non-empty certificate and key paths. Supported Knowledge backends are `memory` and `sqlite`; embedding providers are `dummy` and `sentence-transformers`.

The validator is not a complete schema for every configuration section. A value not covered by explicit validation should not be assumed to have been checked.

## Boot integration

`BootConfiguration.load()` delegates to `Configuration.load()` and then validates. `SystemFactory` validates the supplied configuration again before composing the system and applies additional checks for production Control Plane read-only and deny-all settings.

The installed CLI development default is the packaged resource
`sentinel/configs/development.yaml`. In source checkouts,
`configs/development.yaml` remains available for development and tests.
`configs/production.yaml` is a portable deployment example. Its relative TLS
certificate and key paths are defaults interpreted from the process working
directory. Production deployments should normally override both paths using
`SENTINEL_CONTROL_PLANE_TLS_CERTFILE` and
`SENTINEL_CONTROL_PLANE_TLS_KEYFILE`. Both environment variables must be set
together. If neither is set, the configured YAML paths are used. The
configuration validator still requires non-empty TLS paths in the YAML
configuration.
