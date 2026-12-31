# Sentinel OS desktop prototype

This directory contains the first visual frontend shell for the futuristic Sentinel OS desktop concept.

## Run locally

Open `index.html` in a modern browser. No package installation or build step is required.

## Included

- Responsive dark/cyan desktop layout and module navigation.
- Local view switching for planned Sentinel modules.
- Accessible command input with keyboard submission and live status feedback.
- Reduced-motion support and visible keyboard focus indicators.
- Explicit preview labels where backend integrations are not connected.

## Not connected

This is a frontend prototype, not a production desktop application. It does not yet connect to the Python UI service, AI runtime, microphone, memory store, automation engine, plugin manager, or security telemetry. System and security panels show unavailable states rather than fabricated health data.

## Next integration steps

1. Define a versioned, authenticated local API contract for view state and system status.
2. Select and validate the desktop host and packaging approach.
3. Connect navigation to the existing Python UI service.
4. Add real AI chat and voice adapters with permission and error states.
5. Replace placeholder telemetry with source-backed system metrics.
6. Add end-to-end accessibility and cross-platform UI tests.
