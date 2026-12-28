# Implementation Manifest

## Stage C finalization worktree changes

This continuation changed the following files for the Stage C closeout:

- Plugin execution and persistence: `sentinel/plugins/manifest.py`,
  `sentinel/plugins/secure_runtime.py`, `sentinel/plugins/state_store.py`,
  `sentinel/runtime.py`.
- Worker lifecycle and cancellation: `sentinel/execution/isolated_worker.py`,
  `sentinel/execution/exceptions.py`.
- Workflow/scheduler routing: `sentinel/automation/secure_runtime.py`.
- Regression coverage: `tests/plugins/test_secure_runtime.py`,
  `tests/execution/worker_fixtures.py`, `tests/memory/test_maintenance_service.py`,
  `tests/test_memory_key_provisioning.py`,
  `tests/control_plane/test_transport_server.py`.
- Windows resource fixes: `sentinel/memory/maintenance.py`,
  `sentinel/control_plane/transport_server.py`.
- Architecture records: `docs/architecture/26-plugin-system.md`,
  `docs/architecture/30-plugin-worker-workflow-device-boundaries.md`,
  `docs/implementation-manifest.md`.

These files are part of a larger pre-existing dirty worktree. This list does
not imply that other tracked or untracked files in that worktree were created
by this continuation.

## Sentinel OS Plugin and Worker Stage C continuation

### Baseline and preservation

- Repository: `C:\Users\RNIT\sentinel-os-main`
- Branch at start: `work/hardening-followup-20261124`
- HEAD at start: `4912d5f64b76e68e203c152ad57052b9b749c12a`
- Python at start: 3.13.17
- The pre-existing worktree contained extensive tracked modifications and
  untracked files. They were inspected and preserved; no Git state changes
  were performed.
- A timestamped external backup was completed and verified before this
  implementation began. The backup was held in the Codex-managed temporary
  directory and is not part of the repository.
- The MIT license was not modified.

### Files inspected for this stage

- `sentinel/plugins/secure_runtime.py`
- `sentinel/plugins/isolated.py`
- `sentinel/plugins/manager.py`
- `sentinel/execution/isolated_worker.py`
- `sentinel/execution/worker.py`
- `sentinel/runtime.py`
- `sentinel/boot/system_factory.py`
- `sentinel/security/action_policy.py`
- `tests/plugins/test_secure_runtime.py`
- `tests/plugins/test_isolated.py`
- `tests/execution/test_isolated_worker.py`
- Plugin and worker architecture documentation.

### Files modified or created by this stage

- Modified `sentinel/plugins/secure_runtime.py` to require a host trust match
  for registration and revalidate trust around lifecycle execution.
- Modified `sentinel/plugins/isolated.py` to pass the registered hook digest to
  worker admission and consume a one-use worker-bound dispatch permit.
- Modified `sentinel/execution/isolated_worker.py` to bind the expected source
  digest into the policy action and worker request, and reject missing,
  forged, mismatched, or spent plugin dispatch permits.
- Modified `sentinel/execution/worker.py` to verify and execute the exact
  entry-source bytes without executing package initializers first.
- Modified `sentinel/runtime.py` to load explicit trust and revocation records
  from configuration; missing trust configuration trusts no plugins.
- Created `sentinel/plugins/manifest.py` with immutable data-only manifests,
  host trust records, revocation synchronization, and import-free source
  hashing.
- Created `sentinel/plugins/dispatch.py` with unforgeable-by-construction,
  separate service-held issuer and worker-held consumer capabilities, with
  one-use permits bound to the plugin owner and exact hook invocation.
- Modified `tests/plugins/test_secure_runtime.py` with explicit trusted records
  and adversarial registration, source hash, entrypoint substitution,
  direct adapter, revocation, and manifest immutability checks.
- Created `tests/plugins/test_dispatch.py` for permit forgery, mutation,
  binding, and replay rejection.
- Modified `tests/plugins/test_isolated.py` to exercise plugin proxies using
  their worker-bound dispatch authority.
- Modified `tests/test_runtime.py` to verify composition defaults to no trusted
  plugin versions and loads configured trusted/revoked version counts.
- Modified `docs/architecture/26-plugin-system.md` and
  `docs/architecture/30-plugin-worker-workflow-device-boundaries.md` to
  describe the trust model and limitations.
- Created this implementation manifest.

### Security issues addressed

- The authenticated plugin API previously accepted syntactically valid,
  caller-selected hook references without an out-of-band trust record.
- A trusted module digest was insufficient unless the exact callable reference
  was also bound; the new trust record binds both.
- Host-side trust checks locate and hash source without importing it. The
  worker rechecks the digest and executes the bytes it checked.
- Trust revocation is serialized with admitted lifecycle hooks and typed
  operations; its durable commit blocks later admissions.

### Remaining blockers and limitations

- Plugin registration, lifecycle state, and revocations persist in the SQLite
  plugin state store and are revalidated against host trust during restoration.
- Entry and explicitly pinned dependency source digests are checked by the
  verified loader. All other dependency behavior remains part of the trusted
  host environment.
- Package initializers are intentionally not executed by the verified entry
  loader; entry modules requiring initializer side effects need migration.
- Typed plugin operations and secure Workflow/Scheduler plugin-action routing
  are implemented through host-trusted declarations. Model-proposed plugin
  submission remains unimplemented.
- The worker does not provide complete OS sandboxing. Linux Bubblewrap and
  Windows Job Object behavior remain platform-specific and must not be
  described as comprehensive filesystem, credential, or network isolation.
- Device and cross-device synchronization work remain separate stages.

### Validation

- `python -B -m pytest tests/plugins/test_secure_runtime.py tests/plugins/test_isolated.py tests/plugins/test_dispatch.py tests/execution/test_isolated_worker.py tests/test_system_factory.py::test_system_factory_runs_authorized_task_and_worker_with_shared_policy -q -p no:cacheprovider -p no:cov`
  - 46 passed, 3 skipped, 0 failed; 18.99 seconds.
  - Three skips are platform-specific POSIX/Bubblewrap checks on Windows.
- Runtime/SystemFactory/workflow/scheduler/action-policy regression batch:
  196 passed, 0 failed; 25.60 seconds.
- Ruff on the changed Python files: passed after correcting import ordering and
  formatting findings.
- MyPy on the six changed production modules: passed, no issues found.
- Full repository suite: not run as part of this continuation.
- Disposable Linux full-suite validation was unavailable: Docker engine access
  returned a permission-denied error and `wsl --list --quiet` returned
  `Wsl/E_ACCESSDENIED`. No permissions or system settings were changed.
- `git diff --check`: exit code 0; Git emitted existing LF-to-CRLF working-copy
  warnings. No whitespace errors remained.

## Stage C completion continuation (current work)

### Starting state and preservation

- Starting repository, branch, and HEAD are recorded above. At this continuation,
  the same branch and HEAD remained checked out with the extensive pre-existing
  worktree modifications intact.
- A verified timestamped external backup was created before implementation at
  the Codex-managed temporary path recorded in the earlier session. That path
  is no longer present in the current temporary filesystem, and the backup
  could not be re-verified here. No backup was deleted or moved by this task.
- No Git state-changing command was run. The MIT license was not changed.

### Implemented in this continuation

- Added `sentinel/plugins/state_store.py`: SQLite-backed plugin registration,
  lifecycle state, and revocation records. Records contain only data-only
  manifests, owner identity, version, and state.
- Updated `sentinel/plugins/secure_runtime.py` and `sentinel/runtime.py` to
  compose durable plugin state, revalidate trust on restoration, restore only
  inactive registrations, quarantine malformed or mismatched rows, and persist
  revocation. Production defaults to a separate plugin database; nonproduction
  must configure one to enable registration.
- Added host-pinned dependency hash configuration and policy binding. The
  isolated worker checks pinned Python source bytes immediately before executing
  them and rejects source substitution. Parent packages must also be pinned.
- Updated the Windows worker launch path to create the process suspended, assign
  it to a Job Object, and resume it only after assignment.
- Added restart, revocation, corruption, changed-trust, concurrent-registration,
  persistence-failure, dependency-mismatch, and worker dependency-substitution
  tests.
- Updated plugin architecture documentation with persistence and dependency
  verification limits.

### Explicit remaining scope

- Dependency pins do not prohibit arbitrary dynamic imports. Unpinned imports,
  package resources and data files, native extensions, external executables,
  and filesystem replacement outside the pinned source loader are not covered.
- Plugin declarations beyond lifecycle hooks remain metadata. Typed plugin
  operations are host-pinned, schema-validated, ActionPolicy-admitted and
  dispatched through one-use worker permits. Declarative workflows and
  scheduler occurrences can route only registered plugin operation IDs and
  versions through that dispatcher. Model-proposed plugin submission and
  arbitrary callable dispatch are not exposed.
- Durable revocation blocks new admissions after its SQLite commit. A
  synchronous lifecycle hook or operation admitted before that point can
  finish. New operation admissions also require persisted enabled state at
  their transactionally ordered admission check.
  Workflow cancellation propagates to the worker and terminates it when seen;
  an operation that may have launched is recorded as uncertain. Lifecycle
  hooks are not forcibly terminated on revocation.
- SQLite plugin state is not a tamper-evident audit log. Audit durability
  remains the responsibility of the configured ActionPolicy audit recorder.
- Worker process isolation is not a complete OS sandbox. Linux Bubblewrap and
  macOS-specific behavior were not verified in this Windows environment.

### Validation for this continuation

- Plugin and isolated-worker focused suite: 147 passed, 3 skipped, 0 failed;
  skips are POSIX process-group/rlimit assertions and Linux Bubblewrap on
  Windows.
- Combined plugin, worker, runtime, SystemFactory, automation, scheduler,
  execution-runtime, ActionPolicy, and audit regression suite:
  343 passed, 3 skipped, 0 failed on Windows.
- The full repository command `python -B -m pytest tests -q
  -p no:cacheprovider -p no:cov --tb=short` completed on Windows Python
  3.13.17: 3,204 passed, 0 failed, 24 skipped in 705.34 seconds. The former 23
  `WinError 5` hard-link failures were addressed with Windows same-directory
  no-overwrite rename publication while POSIX retains `os.link`; the named-pipe
  test now uses shared SQLite state and per-process result files while keeping
  real spawned-process concurrency. The formerly fatal TLS stop race was fixed
  by having the handler own and close active sockets after shutdown interrupts
  I/O, with bounded worker joining; focused transport tests and the full suite
  passed on Windows.
- The 24 full-suite skips are platform/environment cases: Linux Bubblewrap and
  process-group behavior, POSIX resource limits, and symbolic-link tests blocked
  by Windows `WinError 1314` privilege restrictions. Linux and macOS worker,
  Bubblewrap, and filesystem behavior remain unverified here and require native
  CI runners.
- Ruff and MyPy were run on changed production modules. Ruff passed. MyPy passed
  with no issues in seven production files. A first Ruff pass identified only
  formatting/import-order issues, which were corrected.
- Ruff passed on the changed Python files. MyPy passed with no issues in nine
  changed production files. `git diff --check` exited 0; Git emitted existing
  LF-to-CRLF warnings from the dirty Windows worktree.
- The later Stage C reliability pass added actual plugin-operation crash,
  malformed/closed response, timeout, cancellation, concurrent invocation,
  restart restoration, active-revocation, workflow/scheduler cancellation and
  suspended-worker startup and Job assignment-failure coverage. The full
  Windows suite above includes these cases. Repository-wide Ruff passed and
  MyPy passed across 326
  source files; Linux and macOS execution still depends on the existing CI
  matrix (`ubuntu-latest`, `macos-latest`).

### Stage C closure continuation

- Operation output validation now checks cancellation before returning the
  result. Cancellation observed after worker completion is audited as
  cancelled, publishes no result, and retains `side_effect_possible=True`.
- Plugin operation admission now checks durable enabled state and revocation
  at one SQLite ordering point. A disable transition ordered before that check
  denies launch; admitted operations retain the documented may-finish policy.
- Deterministic tests cover competing enable/disable transitions and revocation
  ordered after admission. A SQLite-backed high-risk approval test proves
  missing, invalid, argument-mismatched, and replayed approvals are denied and
  that the exact approved invocation executes once with audit records.
- Linux CI installs Bubblewrap and runs the real isolation integration test as
  a required step. The workflow fails if that test reports a skip, so a passing
  native Linux job demonstrates that the runner exercised the profile.
- Native Linux and macOS results are pending until their CI matrix jobs pass.
