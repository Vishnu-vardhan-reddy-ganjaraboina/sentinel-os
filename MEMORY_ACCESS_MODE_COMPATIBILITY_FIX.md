# Sentinel OS — Secure Memory Compatibility Correction

## Why this correction exists

The Windows integration run found two regressions after enabling secure-by-default
memory access:

1. The SDK memory workflow used unscoped memory without explicitly selecting
   local-only mode.
2. An existing production capability flow used a registered identity plus an
   explicit approval reference, but no interactive session.

## Corrections

- The SDK test now explicitly opts into `MemoryAccessMode.LOCAL_ONLY`. This is
  intentional: local-only mode is an explicit single-user compatibility mode,
  not the secure default.
- Secure orchestration still requires a live session for ordinary user-facing
  requests and all personal-memory reads/writes.
- A narrow internal exception permits identity-only execution only when all of
  these are true: the exact identity object is registered with the configured
  SecurityManager, the request carries an `ActionApproval`, the request names a
  capability, an ActionPolicy is configured, and no custom handler bypasses the
  capability execution path. The capability policy still consumes and validates
  the approval against the principal and action fingerprint.
- This identity-only path is memory-blind in secure mode: it receives no shared
  memory search results and its orchestration result is not persisted to the
  shared system-memory namespace. A live session is required for personal-memory
  context and persistence.
- Fixed `MemoryRuntimeService` return annotations that collided with its
  `list()` method by using `builtins.list`.
- Corrected the memory package export import ordering.
- Added a regression test rejecting an unregistered/forged identity even when
  it supplies an approval reference.

## Files

- `sentinel/memory/runtime.py`
- `sentinel/memory/__init__.py`
- `sentinel/orchestration/manager.py`
- `tests/test_sdk.py`
- `tests/test_runtime.py`

## Validation in the isolated working copy

- `compileall -q sentinel tests`: passed.
- Targeted memory/security/agent/orchestration/runtime/integration/SDK tests and
  the affected production SystemFactory capability test: **529 passed**.
- Full isolated pytest run exceeded the available execution window at 31%; no
  full-suite pass is claimed for this correction.
- Ruff and MyPy executables are not installed in the isolated environment.
  The two MyPy annotation findings were corrected and the one Ruff import-order
  finding was corrected manually; run both tools in the Windows environment.

This correction is not a production security certification. The approval-backed
identity-only exception is intentionally limited to approved capability dispatch
and must not be generalized to normal user orchestration or memory access.
