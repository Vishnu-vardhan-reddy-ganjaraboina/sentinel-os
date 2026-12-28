# Brain engine

## Purpose

The Brain subsystem resolves user input and creates structured plans. Its current deterministic engine is deliberately separate from capability execution and authorization.

## Components

- `IntentResolver` converts text input and optional context into an `Intent`; the default resolver is deterministic.
- `BrainContext` carries a context identifier and associated data.
- `BrainPlanner` creates a plan, records context-source counts, and may recommend a capability through lexical matching against caller-supplied capability metadata.
- `BrainEngine` serializes plan execution with a lock and exposes a `BrainState`.
- `BrainManager` and `BrainService` provide management and service-facing APIs.
- `BrainRuntimeService` optionally exposes evidence-grounded reasoning when a `ReasoningProvider` is explicitly configured.

## Execution boundary

The planner's `execute` step is a plan description; `BrainEngine` does not invoke a capability. Recommendations are informational and are not authorization decisions. Actual operations must pass through the capability and execution layers, where identity, policy, approval, and task admission are enforced.

The optional evidence-grounded runtime returns a validated answer and evidence summary from caller-supplied memories and knowledge. It does not execute actions. No model provider is configured by default.

## Current limitations

The default planner uses deterministic lexical matching rather than autonomous model reasoning. The Brain does not train models, self-modify its code, or independently grant itself permissions.
