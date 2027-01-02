# Sentinel OS Threat Model

**Status:** initial engineering threat model; requires review before production use.

## Security objectives

1. Keep credentials, memory, and user data confidential and owner-scoped.
2. Prevent unauthenticated or unauthorized actions from reaching host effects.
3. Preserve integrity and traceability of privileged actions.
4. Bound resource consumption and stop managed work reliably.
5. Recover safely from crashes, corruption, interrupted updates, and key loss.
6. Make trust decisions explicit, reviewable, and revocable.

## Assets

- User identities, sessions, credentials, API tokens, and OS keyring entries.
- Persistent memory, knowledge, workflow definitions, schedules, and user files.
- Action and control-plane audit records.
- Plugin packages, manifests, executable files, and worker inputs/outputs.
- Policy rules, approval records, configuration, update metadata, and signing keys.

## Trust boundaries

- User/UI/API requests to the Sentinel service.
- Authenticated session to owner-scoped memory and device records.
- Model-generated proposals to deterministic policy authorization.
- Plugin/capability code to the worker process and host operating system.
- Sentinel process to child processes and external services.
- Local databases and keyring to backups, exports, and cloud synchronization.
- Source repository and CI pipeline to release artifacts and installed updates.

## Adversaries and failure modes

- Malicious or compromised plugin/capability code.
- Prompt injection in documents, web pages, messages, or retrieved memory.
- A local unprivileged process attempting to replace files, race database creation,
  tamper with endpoint registration, or read another user's data.
- A stolen or replayed session, approval, device credential, or sync identity.
- A compromised dependency, build action, package, or release credential.
- Accidental operator misconfiguration, key loss, partial writes, and abrupt shutdown.

## Required controls

| Threat | Required control | Current status |
|---|---|---|
| Model or plugin attempts host execution | Deterministic ActionPolicy, no model-origin host execution | Implemented in core policy; read-only preview API added; continue adversarial tests |
| Child process reads Sentinel secrets | Environment allowlist, no implicit full environment inheritance | Implemented for CommandExecutor and ProcessManager; validate integrations |
| Child process escapes timeout | Process-group/job containment and descendant cleanup | POSIX process groups and Windows Job Object descendant containment are implemented; continue native integration testing, and note that Job Objects do not provide filesystem or network isolation |
| Worker reads host files | Minimal filesystem namespace, no host-root bind, no network by default | Bubblewrap profile narrowed; test on supported Linux distributions before claiming sandbox isolation |
| Worker exceeds its memory budget | Kernel-enforced per-worker memory limit with fail-closed launch and descendant cleanup | Linux `RLIMIT_AS` and Windows Job Object process-memory limit are configured; Darwin skips `RLIMIT_AS` and has no verified equivalent yet |
| Cross-owner memory access | Resolve owner from validated live session; owner-scoped persistent keys | Store/service support exists; production persistence now requires encrypted SQLite + keyring |
| Local desktop IPC impersonation or endpoint replacement | Owner-only Unix socket, peer-UID authentication before frame parsing, strict bounded framing, and inode-checked cleanup | Implemented for Unix-domain transport with Linux/macOS peer-credential checks and cross-platform CI; this is same-UID authentication, not executable identity or confidentiality. Directory ancestry checks reject non-sticky group/other-writable ancestors and require a private final directory, but path-based bind/unlink still has residual TOCTOU exposure against a same-account or privileged adversary; do not claim race-free endpoint creation |
| Database path confusion | Explicit production environment, rooted paths, atomic file creation and identity checks | Both `SQLiteBackend` and `SQLiteControlAuditStore` perform static symlink/reparse-point rejection and descriptor/path identity checks, but both later call `sqlite3.connect(path)`. They do not close the pathname race between validation and SQLite's own path-based open; a replacement can be opened before the post-connect check detects an identity change. Treat this as detection, not prevention, until a handle-bound/native SQLite VFS or equivalent OS-enforced directory protection is implemented and tested |
| Audit tampering | Hash chain plus externally anchored signed checkpoints | Local hash chain exists; external anchoring is not implemented |
| Credential theft | OS keyring, rotation, short-lived sessions, MFA | OS keyring support exists for memory key; full identity MFA/passkeys and rotation lifecycle remain future work |
| Malicious update or dependency | Pinned actions, dependency review, signed releases, SBOM and provenance | CI scanning exists; signed release/provenance pipeline remains incomplete |

## Security assumptions and limitations

- A process running with the same OS account as Sentinel may be able to inspect or
  modify files that the account can access. Application-level permissions do not
  replace OS account isolation.
- The Unix desktop IPC endpoint authenticates the peer's OS UID only. Another
  process running as the same UID is within the trust boundary; peer credentials
  do not establish executable identity. The pathname-based socket setup also
  cannot eliminate every directory substitution race against that same-UID or
  privileged adversary. Use a dedicated service account and a protected runtime
  directory when stronger local isolation is required.
- A subprocess is not a sandbox merely because it has a timeout or separate PID.
- Both SQLite storage and control-plane audit connections are reopened by pathname after their preflight file-descriptor checks. A later identity mismatch can reject and close a connection, but cannot prove that the initial SQLite open or initialization did not touch a raced target. Do not claim hostile same-account path-race resistance from the current checks.
- Bubblewrap is Linux-specific. Windows Job Objects provide resource and process
  lifecycle controls, not filesystem or network isolation by themselves.
- A local hash chain cannot prove that its newest suffix was not deleted if an
  attacker can rewrite the database. External checkpoints are needed for that.
- Encryption is only as strong as key storage, access controls, rotation, and
  recovery. Losing the memory key makes encrypted memory unrecoverable.
- Prompt-injection defenses reduce risk but cannot guarantee that arbitrary model
  outputs or external content are safe. Authorization must remain deterministic.

## Release gates

A production release should not be described as secure or sandboxed until the
supported operating systems have passed the relevant integration tests, security
scans, recovery tests, and manual review of privileged execution boundaries.
