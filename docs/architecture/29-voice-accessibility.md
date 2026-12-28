# Voice and accessibility

`SpeechRecognizer`, `SpeechSynthesizer`, and `SpeechOutput` define provider
interfaces. `VoskRecognizer`, `Pyttsx3Synthesizer`, and `Pyttsx3Output` are
optional offline adapters that import their third-party packages only when
called. Vosk requires a local model directory and mono 16-bit PCM WAV audio at
the configured sample rate. Pyttsx3 uses voices installed by the host system.
No microphone capture, streaming, or audio-device lifecycle is provided by
Sentinel yet.

`VoiceRouter` routes explicitly supplied language tags to registered
providers. Regional tags can fall back to the base language (for example,
`fr-CA` can use a registered `fr` provider). A default language is used only
when configured; unsupported or missing languages fail clearly. Deployments
must register a recognizer backed by the desired language model and a
synthesizer/output backed by an installed voice. Vosk's language value is
routing metadata and does not perform language detection.

Transcript normalization removes control characters and bounds text length.
Speech formatting removes common Markdown decoration. These helpers do not
redact secrets or authorize downstream actions; callers must apply the same
identity and ActionPolicy checks used for text-originated actions.

This environment has not verified optional speech packages, local model files,
installed voices, microphone access, or speaker output. Multilingual routing
is unit-tested with fake providers only.
