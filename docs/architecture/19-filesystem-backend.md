# Filesystem storage backend

## Purpose

`sentinel.storage.backends.filesystem.FilesystemBackend` implements the `StorageBackend` key-value contract by storing each key as a JSON file under a configured root directory.

## Behavior

- The root directory is created during construction and can be re-created by `connect()`.
- Keys must be non-empty strings and cannot contain `/`, `\`, `..`, or a NUL character.
- `set()` deep-copies the supplied value, serializes it as JSON to a temporary file in the storage root, flushes and fsyncs the file, then replaces the target with `os.replace()`.
- `get()` parses JSON and returns a deep copy. Invalid JSON and filesystem failures are translated into storage-specific exceptions.
- `keys()` returns sorted JSON file stems; `clear()` removes `*.json` files.
- An `RLock` protects operations within one backend instance. `disconnect()` closes the backend instance.

## Data model and limitations

Values must be JSON serializable. Python-specific object identity and arbitrary class instances are not preserved. This backend does not encrypt values, provide multi-key transactions, or coordinate locks across independent processes. Atomic replacement protects an individual file update; it does not make a sequence of keys transactional.

The key validation prevents simple path separators and traversal tokens, but this backend should not be treated as a hostile-filesystem sandbox. Choose a trusted storage root and protect its filesystem permissions at the operating-system level.
