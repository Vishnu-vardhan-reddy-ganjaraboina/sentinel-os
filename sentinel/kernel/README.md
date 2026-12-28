# Kernel subsystem

The Kernel coordinates registered service lifecycle, dependency ordering, and the in-process event bus. Services declare dependencies; the dependency resolver determines startup order and shutdown occurs in reverse order. Failed startup triggers rollback of services started during that attempt.

`Bootstrap` owns Kernel creation and startup. Application composition supplies the service graph. The Kernel is not a domain service and does not itself implement reasoning, storage, device drivers, or capability execution. It is also not an operating-system sandbox.

See [the Kernel architecture note](../../docs/architecture/02-kernel.md) and [ADR-0002](../../docs/decisions/ADR-0002-kernel-design.md).
