# Windows desktop IPC security design

## Status

Implementation and security acceptance baseline for the Windows named-pipe
transport. The repository now contains a Windows named-pipe client, listener,
server, peer-token SID verification, restrictive DACL construction, remote-client
rejection, and Windows-only integration tests. This is implementation evidence,
not a production security sign-off; the gates below remain required.

## Security objectives

The Windows transport must preserve the existing desktop gateway boundary and
must not turn the local IPC endpoint into an unauthenticated API.

It must:

1. Restrict pipe access to the interactive user's SID and LocalSystem.
2. Reject remote clients (the pipe must use
   `PIPE_REJECT_REMOTE_CLIENTS`).
3. Verify the connected client's effective token SID against the SID captured
   by the server at startup. A pipe name, process ID, or client-supplied
   identity string is not authentication.
4. Authenticate before reading any IPC frame or dispatching to the gateway.
5. Reuse `ipc_protocol.receive_frame` and `send_frame`, preserving the
   protocol version, strict JSON validation, and 1 MiB frame limit.
6. Keep bearer-session authentication and permission checks in
   `DesktopAPIGateway`; OS identity is an additional transport boundary.
7. Fail closed when token acquisition, SID extraction, impersonation, or
   impersonation reversal fails.
8. Bound connection and I/O waits, and close all handles on every failure path.

## Required Win32 construction

- Obtain the server process token and resolve its TokenUser SID.
- Build a protected security descriptor (DACL) granting generic-all only to
  that SID and LocalSystem. Do not use a null DACL, inherited broad ACEs, or
  the interactive-users group.
- Create the pipe with
  `PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE` for the first
  instance, byte mode, bounded buffers, and `PIPE_REJECT_REMOTE_CLIENTS`.
- Use an explicit security-attributes structure and retain/free the security
  descriptor only after pipe creation has consumed it.
- On connection, impersonate the pipe client, open the thread token, query
  TokenUser, compare the binary SID to the captured server SID, then revert.
  Any failure—including failure to revert—must reject and close the client.
- Do not trust `GetNamedPipeClientProcessId` as an identity proof. It may be
  logged for diagnostics only after OS token authentication.

## Request lifecycle

1. Create one pipe instance with the restrictive DACL.
2. Wait for a client with a finite timeout and handle
   `ERROR_PIPE_CONNECTED` as a successful connection race.
3. Authenticate the client token before reading.
4. Read exactly one bounded protocol frame with a deadline.
5. Require a request envelope and exact request payload keys
   `method`, `path`, `headers`, and `body`.
6. Dispatch through the existing gateway and send one response envelope.
7. Flush/disconnect/close the pipe handle, including on malformed input,
   client disconnect, timeout, gateway exception, or shutdown.
8. Recreate the pipe instance only while the stop event is unset.

## Implementation and verification gates

The implementation now exists in `sentinel/desktop/windows_transport.py` and
`sentinel/desktop/windows_server.py`, with native integration coverage in
`tests/desktop/test_windows_server.py`. The remaining acceptance gates are:

- [x] A Windows-only server and client transport exist and use the shared framing.
- [ ] DACL construction is tested against the current user SID and LocalSystem,
  and rejects broad or inherited access.
- [ ] Token authentication accepts the same SID and rejects a different SID.
- [ ] Token query, impersonation, and revert failures fail closed.
- [x] Remote-client rejection is configured at pipe creation.
- [ ] Tests cover malformed/oversized/truncated frames, idle timeout, disconnect,
  shutdown while waiting, repeated shutdown, and handle cleanup.
- [x] Windows CI executes a native named-pipe integration test; Linux and macOS
  suites remain required for the complete cross-platform change.
- [ ] Static analysis and security checks pass for the final integrated commit.

## Explicit non-goals

Named pipes do not provide application-level confidentiality from processes
already running as the same Windows user. The bearer session remains required.
Executable identity and signed-client verification are separate controls and
must not be implied by SID authentication.
