# Shared RAG Architecture — Digital Audit Copilot

## 1. Overview

The **Shared RAG Infrastructure** (`app/knowledge/`) is a project-wide, agent-agnostic knowledge ingestion and retrieval service. It is NOT owned by Digital Audit Agent or any single agent; instead, it is exposed as a centralized service (`shared_rag_service`) that can be consumed by:

- **Main Orchestrator Agent** (`app/agents/orchestrator.py`)
- **Digital Audit Agent** (`app/agents/audit_agent.py`)
- **Future Specialist Agents**
- **Non-agent backend services** (e.g., FastAPI endpoints, background jobs, analytics services)

---

## 2. Architecture Diagram

```mermaid
flowchart LR
    subgraph Consumers ["Project-Wide Consumers"]
        Orch["Main Orchestrator Agent"]
        Audit["Digital Audit Agent"]
        Future["Future Specialist Agents"]
        Services["Non-Agent Backend Services"]
    end

    Consumers -->|"ingest_document / retrieve / delete_document"| Service["SharedRAGService\n(app/knowledge/services/rag_service.py)"]

    subgraph Pipeline ["Shared RAG Pipeline (app/knowledge/)"]
        Ing["Ingestion\n(document_loader, parser, ocr, chunker)"]
        Emb["SharedEmbeddingService\n(gemini-embedding-2)"]
        Ret["SharedRetriever\n(query_processor, context_builder, retriever)"]
        Cat["SharedKnowledgeCatalogue\n(Metadata & Reindex Registry)"]
    end

    Service --> Ing
    Ing --> Emb
    Service --> Ret
    Service --> Cat

    subgraph Stores ["Storage Backends"]
        Chroma["SharedChromaStore\n(shared_knowledge_v1)"]
        GuideSvc["Existing KnowledgeService\n(GUIDELINE scope)"]
        AttachSvc["Existing AttachmentService\n(CONVERSATION_ATTACHMENT scope)"]
    end

    Emb --> Chroma
    Ret -->|"USER / WORKSPACE / PROJECT / AGENT"| Chroma
    Ret -->|"GUIDELINE"| GuideSvc
    Ret -->|"CONVERSATION_ATTACHMENT"| AttachSvc
```

---

## 3. Module Structure

- `app/knowledge/schemas/knowledge_models.py`:
  - `KnowledgeScope`: `USER`, `WORKSPACE`, `PROJECT`, `AGENT`, `GUIDELINE`, `CONVERSATION_ATTACHMENT`
  - `KnowledgeDocument`: Canonical document metadata model
  - `RetrievedChunkItem`: Normalized chunk result with `document_id`, `chunk_id`, `content`, `score`, `scope`, and `metadata`
  - `RetrievalRequest`: Typed query request with scope, `user_id`, `workspace_id`, `conversation_id`, `document_id`, `agent_id`, `top_k`, and `metadata_filters`
  - `RetrievalResult`: Typed output containing `items`, `context_text`, `sources`, and `total_found`
- `app/knowledge/ingestion/`:
  - `parser.py`, `ocr.py`, `chunker.py`, `document_loader.py` — wraps and reuses existing `app.modules.knowledge.ingestion.*` utilities without duplicating parsing/OCR logic.
- `app/knowledge/embeddings/embedding_service.py`:
  - `SharedEmbeddingService` subclassing existing `GeminiEmbedder` (`gemini-embedding-2`).
- `app/knowledge/vectorstore/chroma_store.py`:
  - `SharedChromaStore` using ChromaDB `PersistentClient` on a shared collection (`shared_knowledge_v1`) with `$and` metadata filtering.
- `app/knowledge/retrieval/`:
  - `query_processor.py`, `context_builder.py`, `retriever.py` (`SharedRetriever`) — routes `GUIDELINE` queries to `KnowledgeService`, `CONVERSATION_ATTACHMENT` queries to `AttachmentService`, and `USER`/`WORKSPACE`/`PROJECT`/`AGENT` queries to `SharedChromaStore`.
- `app/knowledge/services/rag_service.py`:
  - `SharedRAGService` & singleton `shared_rag_service`.

---

## 4. Scopes & Isolation Guarantees

| Scope | Isolation Key(s) | Backend | Use Case |
|---|---|---|---|
| `WORKSPACE` | `workspace_id` | `SharedChromaStore` | Shared workspace playbooks, policies, domain docs |
| `USER` | `user_id` (+ optional `workspace_id`) | `SharedChromaStore` | User-private knowledge; cross-user queries are isolated |
| `PROJECT` | `workspace_id` + `document_id` | `SharedChromaStore` | Project-specific reference corpora |
| `AGENT` | `agent_id` (+ optional `workspace_id`) | `SharedChromaStore` | Agent-scoped reference instructions/SOPs |
| `GUIDELINE` | `guideline_id` / `workspace_id` | `KnowledgeService` | Existing audit guidelines |
| `CONVERSATION_ATTACHMENT` | `conversation_id` / `workspace_id` | `AttachmentService` | Chat-uploaded attachments |

Every `SharedChromaStore` query builds a ChromaDB `$and` filter enforcing `scope` and any provided `workspace_id`, `user_id`, `document_id`, `conversation_id`, or `agent_id` so one user or workspace cannot read another's isolated chunks.

---

## 5. Lifecycle & APIs

### Ingestion & Re-indexing
- `shared_rag_service.ingest_document(filename=..., content=..., scope=..., user_id=..., workspace_id=...) -> KnowledgeDocument`
- `shared_rag_service.ingest_documents(items) -> list[KnowledgeDocument]`
- `shared_rag_service.reindex_document(document_id=..., user_id=...) -> KnowledgeDocument`
- `shared_rag_service.delete_document(document_id=..., scope=..., workspace_id=..., user_id=...) -> bool`

### Retrieval
- `shared_rag_service.retrieve(RetrievalRequest(...)) -> RetrievalResult`
- `shared_rag_service.retrieve_for_workspace(query=..., workspace_id=..., user_id=..., top_k=5) -> RetrievalResult`
- `shared_rag_service.retrieve_for_user(query=..., user_id=..., workspace_id=..., top_k=5) -> RetrievalResult`
- `shared_rag_service.retrieve_by_document(query=..., document_id=..., scope=..., workspace_id=..., user_id=..., top_k=5) -> RetrievalResult`

---

## 6. Usage Examples

### From Main Orchestrator
```python
result = shared_rag_service.retrieve(
    RetrievalRequest(
        query=state["question"],
        scope=KnowledgeScope.WORKSPACE,
        workspace_id=state["workspace_id"],
        user_id=state["user_id"],
        top_k=5,
    )
)
```

### From Digital Audit Agent (or any Specialist Agent)
```python
result = shared_rag_service.retrieve(
    RetrievalRequest(
        query=query,
        scope=KnowledgeScope.GUIDELINE,
        document_id=guideline_id,
        workspace_id=workspace_id,
        top_k=5,
    ),
    knowledge_service=knowledge_service,
)
```

### From a Non-Agent Backend Service
```python
from app.knowledge import shared_rag_service

def search_workspace_policies(workspace_id: str, query: str):
    return shared_rag_service.retrieve_for_workspace(
        query=query,
        workspace_id=workspace_id,
        top_k=5,
    )
```
