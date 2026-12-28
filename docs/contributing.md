# Contributing to Sentinel OS

Contributions should preserve the project's security-first, modular architecture.

## Before changing code

1. Read the relevant subsystem documentation and implementation.
2. Identify the public contract and its current callers before adding or changing APIs.
3. Prefer a focused change over a broad refactor.
4. Do not introduce a second implementation of an existing identity, storage, serialization, or lifecycle contract without an explicit migration plan.

## Implementation expectations

- Keep changes typed and compatible with Python 3.13+.
- Add or update tests for behavior and failure modes.
- Keep authorization separate from planning and recommendation.
- Do not weaken production defaults to make tests pass; configure tests explicitly for the environment they intend to exercise.
- Avoid embedding machine-specific absolute paths, credentials, tokens, certificates, or private keys.
- Update documentation when behavior, configuration, security boundaries, or public APIs change.

## Local checks

Run Ruff, MyPy, and the full pytest suite as described in [the development guide](development.md). Also check local Markdown links when changing documentation.

## Pull requests

A pull request should explain the problem, the behavioral change, compatibility impact, security implications, and verification performed. Include the exact test commands and results. Call out platform-specific skips and any checks that could not be run. Do not claim a subsystem is production-secure or fully sandboxed unless the relevant enforcement is implemented and tested end to end.
