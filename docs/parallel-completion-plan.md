# Sentinel OS Parallel Completion Plan

**Created:** 2026-12-31  
**Feature work branch:** `features/parallel-product-completion-20261231`  
**Integration baseline:** `58a3d5903f4503082eea4e7bef23c810d237e067`  
**Baseline CI:** workflow run `52986079009` — Windows, Ubuntu, and macOS passed.

## Operating model

Feature delivery and hardening proceed in parallel, with integration as a separate gated activity. A feature is not complete merely because its code exists: each item needs acceptance criteria, tests, platform evidence where relevant, documentation, and a recorded integration result.

### Track A — Stabilization and security

1. Resolve remaining command-execution and process-lifecycle edge cases.
2. Complete SQLite path/open and locking architecture; do not describe the OFD research bridge as a production SQLite VFS.
3. Complete Windows reparse-point and filesystem-isolation validation.
4. Complete macOS helper authentication, resource containment, and failure/replay validation.
5. Complete identity/session, key lifecycle, audit anchoring, endpoint registry, and plugin trust controls.
6. Run adversarial tests and record residual risks.

### Track B — Product feature completion

1. **AI and agent orchestration:** provider abstraction, routing, tool permissions, cancellation, timeouts, retry policy, observability, and offline/error behaviour.
2. **Voice and multilingual interaction:** device/provider adapters, speech recognition, TTS, interruption, accessibility controls, privacy boundaries, and end-to-end device tests.
3. **Desktop and accessibility:** application shell, onboarding, settings, status surfaces, keyboard navigation, screen-reader semantics, high contrast, and supported-platform packaging.
4. **Memory and recovery UX:** owner-scoped encrypted export/import, key recovery, backup/restore workflows, progress and failure reporting.
5. **Plugin experience:** trust center, signed publisher visibility, capability review, permission grants, revocation, and safe lifecycle management.
6. **Security Center and emergency controls:** posture summary, actionable findings, lockdown workflow, recovery path, and auditable state changes.
7. **Workflow automation:** schedule authoring, approval/resume, cancellation, run history, notifications, and restart recovery.

### Track C — Integration and release acceptance

1. Define acceptance tests before merging each feature.
2. Run targeted tests and lint/type checks on the owning branch.
3. Integrate through reviewed commits; avoid concurrent edits to the same files.
4. Run the full CI matrix on the integrated branch.
5. Require dependency/secret scans, SBOM, signing/provenance, installer/update/rollback tests, migration rehearsal, and operational runbooks before production sign-off.

## Initial sequencing

| Work item | Track | Dependency | Exit evidence |
|---|---|---|---|
| Confirm CI baseline | A/C | None | All required platform jobs pass |
| Inventory existing AI/voice/desktop entry points | B | Baseline checkout | File-level inventory with gaps, no assumptions |
| Define per-feature acceptance criteria | B/C | Inventory | Testable criteria and owners |
| SQLite native open/locking design | A | Threat model | Reviewed design and adversarial tests |
| Security Center / Plugin Trust UX | B | Existing auth and trust APIs | UI-to-policy integration tests |
| Voice and desktop integration | B | Provider/device interfaces | Supported-platform end-to-end evidence |
| Release pipeline and recovery rehearsal | C | Feature and security gates | Signed artifacts and rollback evidence |

## Branch and merge rules

- Keep the remediation branch as the security/stability stream.
- Keep this branch for product-feature work and feature acceptance documentation.
- Do not merge unverified feature work into the release baseline.
- Prefer small, independently testable commits.
- Never claim a milestone is complete without evidence linked to its acceptance criteria.
- Rebase/merge only after checking the current branch head and CI state; do not force-push or rewrite shared history.

## Status

This document establishes the parallel work model. It does not claim that the listed feature areas are implemented or complete. The next implementation step is a repository-backed inventory of existing AI, voice, desktop, plugin, memory, and workflow surfaces, followed by the smallest high-value feature slice that can be completed and tested independently.
