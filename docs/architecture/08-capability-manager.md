# Capability execution boundary

Capabilities are executable code and must be registered with a
`CapabilityManager` configured with an `ActionPolicy`. Execution creates a
canonical JSON snapshot of the arguments, checks the registered capability
schema, authorizes the action, and consumes a one-use admission receipt before
dispatching the registered `run` callback. Capability ID and version are bound
to the policy resource (`capability:<id>@<version>`). Orchestration uses the
same manager admission path and marks model-proposed calls with the trusted
`MODEL` origin.

`CapabilityManager.get/list`, `CapabilityService.list`, and the corresponding
registry lookup and iteration methods return detached `CapabilityMetadata`
snapshots. They do not return executable instances. Code that previously used
these methods to call capability methods must instead request execution through
the manager/service API. Capability authors continue to implement `run(**kwargs)`;
calling `run` or `execute` directly is rejected. The manager reconstructs fresh
JSON values for the callback from the admitted argument snapshot.

Each registered capability needs a specific `ActionRule`, a matching
`Permission.EXECUTE` grant, a trusted `SecurityIdentity`, and an audit recorder.
Rules should bind both the operation and versioned resource, and should include
an argument schema for the intended inputs. A missing policy or identity fails
closed. No production approval verifier or durable ActionPolicy audit recorder
is supplied by this capability boundary; high-risk capabilities therefore
remain unavailable unless the application composes a trusted approval verifier.

This is an in-process authorization boundary for trusted capability code. It
does not isolate a malicious Python capability from the host process, its
credentials, filesystem, or network. Capability result values are also returned
to the authorized caller without a general secret-redaction policy, so callers
must treat outputs as potentially sensitive.
