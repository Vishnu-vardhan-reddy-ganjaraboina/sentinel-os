# Service health monitor

## Purpose

`sentinel.infrastructure.monitor.Monitor` stores health and lifecycle snapshots for registered Kernel services. It is a state repository, not an active health-probe scheduler.

## Data model

Each `ServiceHealth` record contains the service name, `ServiceState`, healthy flag, start timestamp, last-update timestamp, and error count. The monitor protects its registry with an `RLock`. Returned health records are deep-copied snapshots.

## Operations

- `register_service(name, state)` adds a service record and rejects duplicate names.
- `update_state(name, state)` updates the lifecycle state.
- `mark_unhealthy(name)` clears the healthy flag and increments the error count.
- `mark_healthy(name)` restores the healthy flag.
- `sync_kernel(kernel)` copies the Kernel's service list, lifecycle state, and health result into the monitor.
- `get_health(name)` and `get_all_health()` return snapshots.

The Kernel remains authoritative for its own health calculation. `sync_kernel()` derives running state from the Kernel and records whether the Kernel health snapshot reports the service as healthy.

## Lifecycle and limitations

Initialization is idempotent. Shutdown clears monitored services and prevents later registration or updates. The monitor does not independently call service health checks, restart services, or provide durable history. Monitoring data is in memory.
