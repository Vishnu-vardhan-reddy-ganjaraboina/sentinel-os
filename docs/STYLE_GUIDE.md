# Sentinel OS style guide

This guide records the conventions enforced by the current project configuration.

## Python version and formatting

- Target Python 3.13 or newer.
- Use four spaces for indentation and keep lines within the configured 88-character limit where practical.
- Use Ruff for linting and import ordering. The active rule groups are `E`, `F`, `I`, `UP`, and `B`.
- Add type annotations to public functions and methods. MyPy runs in strict mode for `sentinel`.
- Prefer standard-library types and small, explicit interfaces over untyped dictionaries when a stable domain model exists.

## Design

- Keep domain behavior in its subsystem; the Kernel coordinates service lifecycle and dependencies rather than implementing domain logic.
- Prefer constructor injection for policy, providers, storage, and other external dependencies.
- Keep Brain planning separate from capability execution. A recommendation or plan is not authorization.
- Treat plugin, workflow, device, and task callbacks as executable code. Use the secured runtime paths and ActionPolicy where they are available; do not infer that process isolation alone is a sandbox.
- Preserve compatibility deliberately. Do not add aliases or duplicate models without a documented migration reason.

## Security and data handling

- Fail closed when identity, authorization, approval, or policy information is required but unavailable.
- Do not log credentials, session tokens, private keys, or unredacted sensitive payloads.
- Do not deserialize untrusted data with pickle. Prefer the project's validated JSON serializers.
- Avoid implicit execution, ambient environment inheritance, and arbitrary command construction.
- Document residual limitations; do not describe application-level controls as an operating-system security boundary.

## Tests

- Add tests for public behavior, invalid input, failure paths, and relevant concurrency or authorization boundaries.
- Use temporary directories and isolated test resources. Do not rely on developer machine state.
- Keep tests deterministic and avoid real external services unless a test is explicitly marked and provisioned for them.
