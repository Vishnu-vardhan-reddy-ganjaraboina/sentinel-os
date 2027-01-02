# Desktop release and signing acceptance

## Current status

The Electron package configuration defines Windows NSIS/ZIP, macOS DMG/ZIP,
and Linux AppImage/DEB targets. The repository does not contain organization
signing identities or notarization credentials. Builds produced by the
unsigned candidate workflow are test artifacts only and must not be distributed
as trusted production installers.

## Required organization-owned configuration

- Windows: Authenticode certificate and protected signing service or
  WIN_CSC_LINK / WIN_CSC_KEY_PASSWORD secrets. Verify signature and publisher
  identity after packaging.
- macOS: Developer ID Application identity, hardened runtime, entitlements,
  notarization credentials, stapling, and Gatekeeper assessment on a clean
  machine.
- Linux: repository signing key and signed repository metadata for DEB; publish
  AppImage checksums and signed release metadata.
- Updates: configure a trusted HTTPS update feed, verify publisher signatures
  before install, enforce downgrade/replay policy, stage rollout, and retain a
  known-good rollback target. Never accept unsigned or unverifiable updates.
- Supply chain: retain SBOM, build provenance, dependency audit results, source
  commit, builder identity, artifact hashes, and release approvals.

## Acceptance evidence

A production release is blocked until each supported platform has:
1. A signed installer verified on a clean machine.
2. An update from the previous supported version.
3. A deliberately interrupted update and successful recovery/rollback.
4. A tampered artifact rejected before execution or installation.
5. A verified SBOM and provenance attestation linked to the exact commit.
6. A documented operator recovery procedure.

The unsigned desktop workflow is a build/test lane only. Provenance for an
unsigned artifact does not make the artifact trusted or signed.
