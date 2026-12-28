# Device subsystem

## Purpose

The Device subsystem defines device metadata and lifecycle interfaces and provides an in-process registry and manager. It is an application abstraction, not a device driver framework or a cross-platform operating-system kernel.

## Core API

`DeviceMetadata` stores a device identifier, name, descriptive fields, connection state, capabilities, and properties. `BaseDevice` provides connection state, metadata snapshots, a default health check, and an `execute()` entry point for concrete subclasses. Concrete device implementations supply the operation behavior.

`DeviceRegistry` indexes devices by ID. `DeviceManager` exposes registration, lookup, connect/disconnect, execute, listing, existence checks, and clearing. It preserves `DeviceDisconnectedError` and wraps other execution failures as `DeviceOperationError`.

## Secure runtime

`SecureDeviceRuntimeService` provides an authenticated, owner-scoped device enrollment and operation path using `SecurityService`, `ActionPolicy`, and approval handling. Its health metadata explicitly reports that hardware authentication and physical connections are not supported by this runtime.

## Limitations

The repository does not currently provide native drivers for Windows, Android, iOS, Linux, macOS, or wearable hardware. A registered Python device object is not equivalent to a verified physical device. Cross-device synchronization is a separate, unimplemented subsystem.
