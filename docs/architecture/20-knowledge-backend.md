# Knowledge subsystem

## Purpose and model

The current implementation indexes documents into chunks and retrieves relevant chunks using embeddings. `Document` and `Chunk` are the concrete data models. This implementation should be distinguished from the broader KnowledgeRecord and graph model described in the accepted Knowledge RFC; that RFC contains future design goals that are not all implemented in the current code.

## Indexing pipeline

`KnowledgeService` coordinates an `Indexer` and `Retriever`. The indexer chunks a document, generates embeddings, validates generated chunk identifiers and embedding counts, then replaces that document's indexed representation through the vector store. Per-document locks serialize concurrent updates to the same document. The vector-store contract requires atomic document replacement; the indexer rejects implementations that inherit the base non-transactional replacement method.

## Retrieval pipeline

The retriever embeds the query and asks the configured vector store for the highest-ranked chunks. The default `DummyEmbeddingProvider` keeps the base installation lightweight and deterministic. The optional `SentenceTransformerEmbeddingProvider` loads a local sentence-transformer model when explicitly selected. The [Knowledge Embeddings guide](../knowledge-embeddings.md) documents configuration and operational considerations.

## Storage backends

The default vector store is in-memory. `PersistentVectorStore` stores chunk metadata and embeddings through the storage backend; the runtime can configure SQLite persistence through `knowledge.backend: sqlite` and `knowledge.database_path`. Persistent document replacement requires a storage backend that supports atomic transactions.

## Lifecycle and limitations

`KnowledgeRuntimeService` exposes indexing, reindexing, deletion, and search through a Kernel-managed service. It connects and closes the configured vector store during lifecycle transitions. The current subsystem does not implement every item in RFC-0003: its active model is document/chunk indexing rather than the complete proposed KnowledgeRecord graph, versioning, lifecycle, or event model. Do not treat similarly named empty modules under `sentinel.knowledge` as implemented APIs.
