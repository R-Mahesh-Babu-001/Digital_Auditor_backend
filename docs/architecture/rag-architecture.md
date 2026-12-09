# RAG Architecture — Digital Audit Copilot

## 1. Overview

Digital Audit Copilot implements a document-based Retrieval-Augmented Generation (RAG) system in `digital-audit-backend/app/modules/knowledge/` to allow users to upload audit guidelines and selectively activate a single guideline via `/` slash commands in the chat composer.

Key design principles:
- **Explicit single-guideline activation:** Retrieval is never run across all uploaded documents automatically. A user must explicitly select one indexed guideline (`guideline_id`), and retrieval is strictly scoped to that document and its workspace.
- **Persistent storage:** Document metadata and lifecycle states are stored in SQLite (`knowledge.sqlite3`), original files on disk (`documents/`), and vector embeddings in embedded ChromaDB (`chroma/`).
- **No fabricated fallbacks:** If the embedding API or ChromaDB is unavailable, the system returns an explicit error (`502` / `503`) rather than using a fake in-memory vector store.

---

## 2. Ingestion Pipeline

```
USER UPLOAD (multipart/form-data)
  -> POST /api/knowledge/upload
  -> File Validation (extension, MIME, signature, size <= 10 MB, non-empty)
  -> SHA-256 Content Hash
  -> SQLite Catalogue Duplicate Check (unique per workspace_id + content_hash)
       ├── Duplicate (same workspace, non-FAILED) -> Return existing document_id
       └── New or FAILED retry -> Save file with UUID filename -> Mark PROCESSING
  -> Isolated Format Parser (PDF / DOCX / TXT / MD / CSV / JSON) with source provenance
  -> Format Profile Extraction (section hierarchy, tables, numbering, fields, templates) -> SQLite `guideline_profiles`
  -> Text Normalization & Section-Aware Chunking (~800 tokens, ~120 overlap)
  -> Gemini Embedding 2 (gemini-embedding-2, 768 dims, RETRIEVAL_DOCUMENT, 1 Content per chunk)
  -> ChromaDB Upsert (guideline_chunks_v1, deterministic chunk IDs)
  -> Mark INDEXED (or FAILED + vector cleanup on error)
```

---

## 3. Supported Formats & Parsers

Implemented in `app/modules/knowledge/ingestion/parsers.py` and `validator.py`:
- **PDF (`.pdf`):** `pypdf.PdfReader`, page-level text extraction preserving `page_number`, encrypted PDF rejection, empty/scanned PDF detection (no silent OCR claims).
- **DOCX (`.docx`):** `python-docx`, extracts paragraphs, preserves Heading styles as `section_title`, and formats tables row-by-row with column headers.
- **TXT / Markdown (`.txt`, `.md`):** Preserves `#`–`######` headings as `section_title` and readable Unicode characters.
- **CSV (`.csv`):** Preserves column headers and formats each row with `Header: Value` pairs and `Row N` references.
- **JSON (`.json`):** Validates JSON and flattens nested structures while preserving field key paths.

---

## 4. Chunking & Embedding Model

- **Splitter:** Section-aware segmentation followed by `langchain_text_splitters.RecursiveCharacterTextSplitter` (`RAG_CHUNK_SIZE_TOKENS=800`, `RAG_CHUNK_OVERLAP_TOKENS=120`, approximated at 4 chars/token).
- **Deterministic Chunk IDs:** `{document_id}:{chunk_index}` so retries/upserts never create duplicate chunks.
- **Embedding Model:** Google Gemini Embedding 2 (`GEMINI_EMBEDDING_MODEL=gemini-embedding-2`) via `google-genai` `client.models.embed_content`, configured with `GEMINI_EMBEDDING_DIMENSIONS=768`.
  - Document ingestion uses `task_type="RETRIEVAL_DOCUMENT"`.
  - Query embedding uses `task_type="RETRIEVAL_QUERY"`.
  - Vector dimensionality is validated on every response to guarantee document and query vectors have identical dimensions.

---

## 5. Vector Storage & Metadata Schema

- **ChromaDB:** `chromadb.PersistentClient` at `CHROMA_PERSIST_DIRECTORY` (default `./data/chroma` locally, `/app/data/chroma` in Docker).
- **Collection:** `guideline_chunks_v1` (cosine distance).
- **Chunk Metadata:**
  - `document_id` (UUID v7 string)
  - `workspace_id` (normalized workspace key; `"__default__"` when workspace is null)
  - `chunk_id` (`{document_id}:{chunk_index}`)
  - `chunk_index` (integer)
  - `original_filename` (sanitized filename)
  - `page_number` (integer, when applicable)
  - `section_title` (string, when applicable)
  - `content_hash` (SHA-256 hex)
  - `embedding_model` (`gemini-embedding-2`)
  - `embedding_dimensions` (`768`)

---

## 6. Document Lifecycle & SQLite Catalogue

Table `documents` in `knowledge.sqlite3`:
- Lifecycle states: `UPLOADED`, `PROCESSING`, `INDEXED`, `FAILED`, `DELETING`.
- Uniqueness constraint: `UNIQUE(workspace_id, content_hash)` enforces workspace-scoped duplicate detection even under concurrent uploads.
- Failed documents can be retried by re-uploading the same content.

---

## 7. Retrieval & Slash-Command Workflow

1. User uploads a guideline in `UploadGuidelinesModal` -> `POST /api/knowledge/upload`.
2. User types `/` in `PromptDock` -> dropdown lists guidelines for the active workspace (keyboard ↑↓/Enter/Esc and mouse selection supported).
3. Selecting an `INDEXED` guideline stores its `document_id` in frontend state and renders an active pill (`/ISO-27001.pdf`).
4. User submits a question -> frontend sends `{ question, thread_id, guideline_id, workspace_id }` to `POST /api/audit/chat`.
5. `KnowledgeRetriever` validates document existence, workspace match, and `INDEXED` status, embeds the query, and queries ChromaDB with `{"$and": [{"workspace_id": {"$eq": ...}}, {"document_id": {"$eq": ...}}]}`.

---

## 8. LangGraph Integration, Citations & Hyperlink Guard

`app/agents/audit_agent.py` extends the existing `StateGraph(AuditState)`:
- `START` routes conditionally via `_route_start`:
  - **No `guideline_id`:** `START -> audit_agent -> END` (unchanged general audit chat).
  - **`guideline_id` present:** `START -> resolve_guideline -> load_format_profile -> determine_intent`
    - `question_answering`: `retrieve_guideline -> generate_qa_answer -> validate_response -> END`
    - `content_generation`: `retrieve_section_context -> generate_structured_content -> validate_response -> END`
- **Format Profile vs. Knowledge Chunks:** The persisted `GuidelineFormatProfile` (`guideline_profiles` table) governs section order, heading hierarchy, table columns, numbering, and required fields; ChromaDB chunks supply the detailed rules and examples.
- **Citation Ledger & No-Hyperlink Validation:** `app/modules/knowledge/generation/citations.py` and `validator.py` assign `[G1]`, `[G2]`, ... IDs mapped to exact `source_location` provenance, strip any fabricated `[G#]` markers or Markdown/HTML hyperlinks, and perform a controlled repair pass if required sections/columns are missing. Frontend `MarkdownRenderer` (`disableLinks=true`) and `ChatMessage` render citations as plain text with a local expandable **Source References** panel.

---

## 9. Security Boundaries & Known Limitations

- **Untrusted document defense:** Retrieved text is isolated inside `<guideline_evidence>` tags with explicit prompt-injection resistance instructions.
- **Path traversal prevention:** Uploaded files are stored under server-generated UUID filenames (`{document_id}{ext}`) inside `KNOWLEDGE_DOCUMENTS_DIR` with resolved-path verification.
- **No sensitive logging:** Uploaded file contents and API keys are never logged or placed in LangSmith metadata.
- **Authorization limitation:** The current application does not yet have user authentication; `workspace_id` comes from client-side `localStorage` state and therefore provides logical workspace scoping rather than production-grade multi-tenant security.
