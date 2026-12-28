# Device subsystem

The Device subsystem defines metadata and lifecycle contracts for devices registered with the local Sentinel process. Its current implementation includes `DeviceMetadata`, `BaseDevice`, `DeviceRegistry`, and `DeviceManager`. Concrete device classes implement their own operation behavior.

The secure runtime provides authenticated, owner-scoped enrollment and operation requests through `SecurityService`, `ActionPolicy`, and approval handling. Its current health report explicitly indicates that hardware authentication and physical connections are not supported.

This subsystem does not currently ship native drivers for desktop, mobile, or wearable platforms and does not implement cross-device synchronization. See [the Device Manager architecture note](../../docs/architecture/22-device-manager.md).
