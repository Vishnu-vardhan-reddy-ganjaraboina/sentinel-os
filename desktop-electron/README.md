# Sentinel OS native desktop shell

This Electron shell uses context isolation, a sandboxed renderer, a narrow preload bridge, a local IPC client and OS-backed Electron safeStorage for the session token. It never exposes Node APIs to the renderer.

## Host requirement

The Python Sentinel host must already be running, or be launched with:
- `SENTINEL_HOST_EXECUTABLE`: absolute path to a trusted host executable.
- `SENTINEL_HOST_ARGS`: JSON array of arguments (optional).

The host endpoint is supplied in `SENTINEL_DESKTOP_ENDPOINT`; Windows uses a named pipe and Unix-like systems use a Unix-domain socket. The Python host must be configured with the matching endpoint and must authenticate local OS peers before reading frames. This shell does not bootstrap accounts or grant roles.

## Development

`npm install`, then `npm start`. Build unsigned platform packages with `npm run pack`. Signing, notarization, installer updates and rollback are not configured by this repository change; production distribution must supply organization-owned signing identities and CI secrets.
