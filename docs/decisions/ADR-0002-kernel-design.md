# ADR-0002: Kernel lifecycle and service coordination

## Status

Accepted

## Context

Sentinel is composed of independently managed subsystems. Without a central lifecycle owner, services can start in invalid order, depend on partially initialized components, or remain running after a failed startup. Domain services should not need to know how unrelated services are constructed.

## Decision

The Kernel is the central coordinator for service registration, dependency resolution, lifecycle transitions, and the in-process event bus. Services declare dependencies. The dependency resolver determines startup order; shutdown uses reverse dependency order.

Bootstrap owns creation and startup of a Kernel instance. The application/system composition layer supplies the service graph. The Kernel coordinates lifecycle but does not implement Brain reasoning, memory persistence, device operations, plugin behavior, or other domain logic.

If registration binding fails, registration is rolled back. If startup fails, services successfully started during that boot attempt are stopped in reverse order before the original failure is re-raised. Shutdown attempts to stop the registered graph and reports the first failure after attempting cleanup. A service with registered dependents cannot be unregistered.

## Consequences

- Service dependencies are explicit and can be validated before startup.
- Subsystems can be tested independently with focused service graphs.
- Startup and shutdown ordering is centralized and consistent.
- Services communicate through defined interfaces and the Kernel event bus rather than constructing unrelated services directly.
- The Kernel is an application lifecycle boundary, not an operating-system privilege boundary or a sandbox for hostile Python code.
- Long-running or external side effects still require subsystem-specific authorization, resource limits, audit, and recovery.

## Implementation references

The decision is implemented by `sentinel.kernel.kernel.Kernel`, `sentinel.kernel.bootstrap.Bootstrap`, `sentinel.kernel.dependency_resolver.DependencyResolver`, and `sentinel.kernel.lifecycle.LifecycleManager`.
