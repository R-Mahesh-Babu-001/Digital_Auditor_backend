# Agent Architecture — Digital Audit Copilot

## 1. Overview

Digital Audit Copilot uses an extensible **LangGraph Multi-Agent Architecture** built around a single top-level entry point (**Main Orchestrator Agent**), a centralized **Agent Registry**, typed **Agent Contracts**, and a **Project-Wide Shared RAG Infrastructure** (`app/knowledge/`).

- **Main Orchestrator Agent** (`app/agents/orchestrator.py`): The **only** top-level conversational agent and single entry point (`orchestrator_graph`, `run_orchestrator()`).
- **Digital Audit Agent** (`app/agents/audit_agent.py`): The existing 11-node audit workflow converted into a specialist LangGraph subgraph (`digital_audit_subgraph`) registered under `agent_id="digital_audit"`.
- **Agent Registry** (`app/agents/registry.py`): Central catalog (`agent_registry`) for agent registration, capability discovery, availability filtering, and input contract validation.
- **Typed Contracts** (`app/agents/contracts.py`): Shared Pydantic schemas (`AgentMetadata`, `AgentTask`, `AgentResult`, `DelegationRequest`) ensuring uniform parent–child state mapping.

---

## 2. Architecture Diagram

```mermaid
flowchart TD
    User["Client / FastAPI (/audit/chat)"] --> Entry["run_orchestrator()"]
    Entry --> Orch["Main Orchestrator Graph (orchestrator_graph)"]

    subgraph Orchestrator ["Main Orchestrator Agent"]
        O1["orchestrate_intent\n(Intent & Agent Selection)"]
        O2["retrieve_shared_context\n(Optional Shared RAG Pre-fetch)"]
        O3["delegate_to_specialist\n(Registry Lookup + Input Validation)"]
        O4["aggregate_response\n(Result Normalization & Response)"]
        O1 --> O2 --> O3 --> O4
    end

    Orch --> O1
    O3 <--> Reg["AgentRegistry\n(app/agents/registry.py)"]
    O3 -->|"AgentTask"| Sub["Digital Audit Subgraph\n(digital_audit_subgraph)"]
    O3 -.->|"AgentTask (Future)"| Fut["Future Specialist Agents\n(e.g. compliance, accessibility)"]
    Sub -->|"AgentResult"| O4
    Fut -.->|"AgentResult"| O4

    O2 <-->|"RetrievalRequest"| SRAG["SharedRAGService\n(app/knowledge/)"]
    Sub <-->|"RetrievalRequest"| SRAG
    Fut <-.->|"RetrievalRequest"| SRAG
```

---

## 3. Main Orchestrator Agent

Implemented in `app/agents/orchestrator.py`:

- **State (`OrchestratorState`)**: Tracks `question`, `thread_id`, `guideline_id`, `workspace_id`, `conversation_id`, `message_id`, `audit_run_id`, `user_id`, `requested_agent_id`, `selected_agent_id`, `shared_knowledge_scope`, `shared_context`, `shared_sources`, `delegation_task`, `agent_result`, `response`, `sources`, and `error`.
- **Nodes**:
  1. `orchestrate_intent`: Inspects `requested_agent_id` and available agents in `agent_registry`, defaulting to `digital_audit` for audit/guideline/workspace queries or picking the first enabled agent.
  2. `retrieve_shared_context`: Optionally queries `shared_rag_service.retrieve(...)` directly when `shared_knowledge_scope` is provided or when no specialist agent is selected.
  3. `delegate_to_specialist`: Looks up the selected specialist in `agent_registry`, validates `AgentTask` via `validate_agent_input`, invokes the specialist (via `invoke_digital_audit_subgraph` for `digital_audit` or `graph.invoke(...)` for custom agents), and handles failures cleanly. Domain exceptions (`DocumentNotFoundError`, `WorkspaceIsolationError`, `DocumentNotIndexedError`, `EmbeddingServiceError`, `VectorStoreUnavailableError`) propagate to FastAPI for structured HTTP status mapping.
  4. `aggregate_response`: Merges specialist `AgentResult` and any orchestrator-level `shared_sources` into the final `{response, sources, agent_id, thread_id}` payload.
- **Checkpointing**: Compiled with the existing `checkpoint_saver` (`SQLiteCheckpointSaver`).

---

## 4. Digital Audit Agent Subgraph

Implemented in `app/agents/audit_agent.py`:

- **Compiled Subgraph**: `digital_audit_subgraph` (also aliased as `audit_graph` for backward compatibility).
- **11-Node Workflow**:
  - `load_conversation_context`
  - `retrieve_attachment_context` -> calls `shared_rag_service.retrieve(RetrievalRequest(scope=KnowledgeScope.CONVERSATION_ATTACHMENT, ...))`
  - `retrieve_guideline` -> calls `shared_rag_service.retrieve(RetrievalRequest(scope=KnowledgeScope.GUIDELINE, ...))`
  - `retrieve_section_context` -> calls `shared_rag_service.retrieve(RetrievalRequest(scope=KnowledgeScope.GUIDELINE, ...))`
  - `plan_audit_steps`, `inspect_website`, `verify_requirements`, `audit_agent`, `audit_response_composer`, `persist_assistant_turn`
- **Subgraph Adapter**: `invoke_digital_audit_subgraph(task: AgentTask) -> AgentResult` maps `AgentTask` fields (`query`, `thread_id`, `workspace_id`, `user_id`, `conversation_id`, `guideline_id`, `message_id`, `audit_run_id`) into `AuditState`, invokes `digital_audit_subgraph`, and returns a typed `AgentResult` (`agent_id="digital_audit"`, `status`, `response`, `sources`, `metadata`, `error`).
- **Registration**: Automatically registered on module import in `agent_registry` with `agent_id="digital_audit"`.

---

## 5. Parent–Child State Mapping

| Parent (`OrchestratorState`) | Contract (`AgentTask`) | Child (`AuditState`) | Return (`AgentResult`) |
|---|---|---|---|
| `question` | `task.query` | `question` | `result.response` |
| `thread_id` | `task.thread_id` | `thread_id` | `result.metadata["thread_id"]` |
| `workspace_id` | `task.workspace_id` | `workspace_id` | — |
| `user_id` | `task.user_id` | `user_id` | — |
| `conversation_id` | `task.conversation_id` | `conversation_id` | — |
| `guideline_id` | `task.guideline_id` | `guideline_id` | — |
| `message_id` | `task.message_id` | `message_id` | — |
| `audit_run_id` | `task.audit_run_id` | `audit_run_id` | — |
| `shared_context` | `task.shared_context` | available via task context | `result.sources` |

---

## 6. How to Register a Future Specialist Agent

1. Define a LangGraph subgraph or callable accepting an `AgentTask`-compatible dict/model and returning an `AgentResult` (or `{response, sources}`).
2. Define `AgentMetadata`:
   ```python
   from app.agents.contracts import AgentMetadata
   from app.agents.registry import agent_registry

   metadata = AgentMetadata(
       agent_id="accessibility_specialist",
       agent_name="Accessibility Specialist Agent",
       description="Audits WCAG 2.2 AA compliance using shared knowledge.",
       capabilities=["wcag_audit", "shared_rag"],
       enabled=True,
   )
   agent_registry.register_agent(metadata=metadata, graph=my_subgraph)
   ```
3. The Main Orchestrator discovers the new agent automatically via `agent_registry.get_available_agents()` and can route requests to it when `requested_agent_id="accessibility_specialist"` or based on capability matching.

---

## 7. Distinction Between Agents, Graphs, Nodes, Tools, and Services

| Concept | Definition in This Codebase | Examples |
|---|---|---|
| **Production Agent** | Top-level or specialist conversational actor owning an end-to-end LangGraph execution role. Exactly **2** exist in production: `main_orchestrator` and `digital_audit`. | `orchestrator_graph` (`main_orchestrator`), `digital_audit_subgraph` (`digital_audit`) |
| **Subgraph** | A compiled `StateGraph` invoked by the parent orchestrator via explicit `AgentTask` -> `AgentResult` contract mapping. | `digital_audit_subgraph` / `audit_graph` (`app/agents/audit_agent.py`) |
| **Graph Node** | A single Python step function inside a `StateGraph` (`orchestrate_intent`, `retrieve_guideline`, `generate_qa_answer`, etc.). Not an independent agent. | `orchestrate_intent`, `retrieve_shared_context`, `delegate_to_specialist`, `aggregate_response`, `audit_agent`, `generate_qa_answer`, `generate_structured_content` |
| **Tool** | External/deterministic capability or browser/crawler utility invoked by endpoints or workflows (no standalone `@tool` LLM loop). | Playwright browser & crawler utilities (`BrowserService`, `CrawlerService`, `analyzers.py`) |
| **Shared Service** | Agent-agnostic backend infrastructure (persistence, RAG, embeddings, vector store, registry, auth). Never an agent. | `SharedRAGService`, `SharedRetriever`, `SharedChromaStore`, `SharedEmbeddingService`, `AgentRegistry`, `ConversationStore`, `KnowledgeService`, `AttachmentService` |
