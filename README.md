# Sentinel OS

> AI-Native Operating Platform

---

## Vision

Sentinel is an intelligent operating platform designed to understand, plan, execute, learn, and protect.

It is **not** a chatbot.

Instead of answering questions like a traditional AI assistant, Sentinel coordinates secure execution of tasks across multiple devices while keeping the user in control.

---

## Mission

Build a secure, modular, and extensible operating platform capable of:

- Understanding user intent
- Planning complex tasks
- Executing actions safely
- Learning from context
- Operating across multiple devices
- Protecting users through built-in security

---

## Core Principles

- Brain before AI
- Security by default
- Skills instead of prompts
- Modular architecture
- Device independence
- Offline-first where practical

---

## Architecture

Sentinel consists of independent subsystems.

- Kernel
- Brain
- Security
- Memory
- Skills
- AI
- Communication
- Devices
- Voice
- Vision
- Automation

Each subsystem has a single responsibility and communicates through well-defined interfaces.

---

## Current Status

The repository is in active production-hardening development. Core architecture,
runtime, storage, plugin execution, security policy, and cross-platform CI
foundations are implemented to varying degrees. Sentinel is **not yet declared
production-ready**.

The current production-readiness audit covers milestones v140–v185 and records
evidence, remaining blockers, and the distinction between implemented features
and verified production controls:

- [Production-readiness audit v140–v185](docs/production-readiness-audit-v140-v185.md)
- [Security capability roadmap](docs/security/roadmap.md)
- [Threat model and known limitations](docs/security/threat-model.md)
- [Production storage requirements](docs/security/production-storage.md)

Latest audited CI evidence: Ubuntu, Windows, and macOS jobs passed on the
audited base commit. Passing CI does not by itself establish production
readiness; unresolved platform security and release requirements remain.

---

## Long-Term Goal

Create a secure intelligent operating platform capable of running on desktop, mobile, smartwatch, and future devices.

The Brain remains the center of the platform while AI models act only as reasoning engines.

---

## Knowledge Embeddings

Optional local multilingual semantic embeddings can be enabled using the
[Knowledge Embeddings guide](docs/knowledge-embeddings.md).

## License

Sentinel OS is licensed under the [MIT License](LICENSE).
## Security and production deployment

Sentinel's security boundaries, current limitations, and production storage setup are
documented in [SECURITY.md](SECURITY.md), the [threat model](docs/security/threat-model.md),
and the [production storage guide](docs/security/production-storage.md). The security
capability roadmap distinguishes implemented controls from integrations that are not
yet production-ready.
