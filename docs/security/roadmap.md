# Sentinel Security Capability Roadmap

This document distinguishes implemented controls from capabilities that still
require platform integration or production verification.

## Phase 1 — Execution and data protection

- [x] Filter child-process environments; explicit allowlist for additions.
- [x] POSIX process-group cleanup for managed command/process execution.
- [x] Remove whole-host-root bind from the Bubblewrap profile.
- [x] Require encrypted persistent memory in explicit production configuration.
- [x] Separate workflow and scheduler operational databases from action audit storage.
- [x] Require absolute paths in the public production audit-policy bootstrap helper.
- [x] Pre-create SQLite files atomically and compare file identity across connection setup.
- [ ] Complete Windows reparse-point and SQLite path-race integration tests; the general `ProcessManager` now uses a kill-on-close Job Object and has a Windows descendant-termination integration test.
- [ ] Add and verify enforceable macOS worker physical-memory containment; `RLIMIT_AS` is intentionally skipped on Darwin, and monitoring alone must not be described as a hard limit.
- [x] Implement a verified migration utility for legacy workflow/scheduler tables; code and regression tests exist, but operators still need to rehearse the migration against a backed-up real legacy database before production rollout.

## Phase 2 — Identity, audit, and trust

- [x] Use OS keyring-backed memory encryption key retrieval.
- [ ] Add MFA/passkeys and device-bound session lifecycle.
- [ ] Add key rotation, revocation, backup, and recovery workflows.
- [ ] Add signed external audit checkpoints and remote append-only retention.
- [ ] Authenticate and integrity-protect local endpoint registry state.
- [ ] Add signed plugin manifests, trust revocation, and capability review UX.

## Phase 3 — CI and release security

- [x] Cross-platform CI matrix for Linux, Windows, and macOS.
- [x] Add CodeQL workflow and dependency-update automation.
- [x] Pin every GitHub Action used by CI, CodeQL, documentation, and release workflows to reviewed full commit SHAs; Dependabot checks for updates.
- [ ] Add secret scanning and SBOM generation.
- [ ] Add signed release artifacts and provenance/attestation verification.
- [ ] Require test and security workflow success before release publication.

## Phase 4 — Sentinel security features

- [ ] Security Center with posture, events, audit search, and remediation guidance.
- [ ] Emergency lockdown with authenticated activation, audit evidence, and safe recovery.
- [ ] Plugin Trust Center with permission previews, revocation, and version integrity.
- [x] Read-only ActionPolicy preview API reports rule match, permission, and approval requirements without consuming approval or writing audit; a user-facing simulator UI remains unimplemented.
- [ ] Encrypted memory export/import with atomic import and owner verification.
- [ ] Secure updater with signature verification, staged rollout, and rollback.

Phase 4 items are feature specifications, not implemented controls. They must not be
represented in the product UI as available until the corresponding code, tests, and
platform integrations exist.
