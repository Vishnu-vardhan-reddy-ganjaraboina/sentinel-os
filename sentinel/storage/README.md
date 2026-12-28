# Storage subsystem

The Storage subsystem defines a key-value `StorageBackend` contract and concrete in-memory, filesystem, and SQLite implementations. `StorageManager` and the runtime layer compose and expose the configured backend.

The filesystem backend stores JSON values in individual files and uses temporary-file replacement for atomic single-key writes. SQLite provides database-backed storage and supports atomic transactions used by components such as the persistent Knowledge vector store. Transaction support is an explicit backend capability; callers must not assume every backend supports multi-operation atomicity.

The storage layer does not automatically encrypt all stored values. Protect data directories and database files with operating-system permissions and use the dedicated encrypted memory backend where that contract is required. See [the filesystem backend note](../../docs/architecture/19-filesystem-backend.md).
