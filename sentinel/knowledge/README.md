# Knowledge subsystem

The current Knowledge implementation indexes `Document` values into `Chunk` records, generates embeddings, stores vectors, and retrieves relevant chunks for a query. `KnowledgeService` coordinates the `Indexer` and `Retriever`; `KnowledgeRuntimeService` exposes the service through Kernel lifecycle management.

The default embedding provider and vector store are lightweight and in-memory. Optional sentence-transformer embeddings and SQLite-backed persistent vector storage can be selected through configuration. Persistent document replacement requires atomic storage transactions.

The broader KnowledgeRecord graph, versioning, lifecycle, and event goals in RFC-0003 are not all implemented in the current code. See [the Knowledge architecture note](../../docs/architecture/20-knowledge-backend.md) and [the embeddings guide](../../docs/knowledge-embeddings.md).
