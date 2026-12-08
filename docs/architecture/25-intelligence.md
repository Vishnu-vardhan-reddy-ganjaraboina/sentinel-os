# Reasoning runtime

`EvidenceGroundedReasoner` accepts a provider implementing
`ReasoningProvider`. `OpenAICompatibleReasoningProvider` sends bounded,
structured chat-completion requests with standard-library HTTPS support. It
uses `OPENAI_API_KEY` unless a key is supplied explicitly, accepts HTTP only
for loopback local-model endpoints, enforces request/response limits, and
defaults to no retries to avoid duplicate paid requests. A caller can opt into
at most three retries with capped exponential backoff.

Provider output is parsed as JSON and structurally validated by the reasoner.
The provider has no tool-calling path and cannot authorize actions. The
deterministic planner remains the default and does not instantiate this
provider.

The normal runtime exposes `runtime.brain` only when a provider is explicitly
enabled in configuration:

```yaml
brain:
  reasoning:
    enabled: true
    provider: openai-compatible
    model: deployment-selected-model
    base_url: https://api.openai.com/v1
    api_key_env: OPENAI_API_KEY
    timeout_seconds: 30
    max_output_tokens: 1024
    max_request_chars: 64000
    max_response_bytes: 1000000
    max_retries: 0
```

Call `runtime.brain.reason(question, memories=..., knowledge=...)` to request
an answer. Evidence must be explicitly supplied by the caller and is sent to
the configured endpoint; callers must scope and redact it for their user
beforehand. The runtime does not automatically retrieve private Memory or
Knowledge data for the model. The service returns a validated answer, steps,
assumptions, confirmation hint, usage, and evidence references. It cannot
execute capabilities, alter identity, or authorize an action. Action execution
continues through orchestration and ActionPolicy.

Reasoning is disabled by default; unconfigured runtimes retain their existing
four core services. Remote provider connectivity, model-specific response
behavior, cost, and availability have not been verified in this environment.
Streaming, provider cancellation, semantic retrieval provenance, automatic
per-user memory scoping, and desktop interaction remain future work.
