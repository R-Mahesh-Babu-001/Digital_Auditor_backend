"""
Main Orchestrator Agent (`app/agents/orchestrator.py`).

ARCHITECTURAL ROLE:
The Main Orchestrator is the ONLY top-level conversational agent in Digital Audit Copilot
and the single entry point for all conversational requests (`POST /api/audit/chat`).

Responsibilities:
1. Understand user requests and identify intent (`orchestrate_intent`).
2. Discover available specialist agents via `agent_registry.get_available_agents()`.
3. Access project-wide `shared_rag_service` directly when workspace/user/project
   knowledge retrieval is requested (`retrieve_shared_context`), without routing through
   the Digital Audit Agent.
4. Explicitly map parent state into an `AgentTask` (`DelegationRequest`) and delegate
   to the selected specialist subgraph (`delegate_to_specialist`).
5. Aggregate specialist `AgentResult` outputs and handle errors safely (`aggregate_response`).
"""
from typing import Any, Optional, TypedDict
from langgraph.graph import END, START, StateGraph

from app.agents.contracts import AgentResult, AgentTask, DelegationRequest
from app.agents.registry import agent_registry
from app.knowledge.schemas.knowledge_models import KnowledgeScope, RetrievalRequest
from app.knowledge.services.rag_service import shared_rag_service
from app.modules.browser.security import validate_audit_url_input
from app.modules.conversations.store import checkpoint_saver, conversation_store
from app.observability import ensure_thread_id, generate_uuid7, thread_context


class OrchestratorState(TypedDict, total=False):
    """Top-level parent state for the Main Orchestrator LangGraph."""

    user_id: Optional[str]
    workspace_id: Optional[str]
    conversation_id: str
    thread_id: str
    message_id: str
    assistant_message_id: str
    user_message: str
    conversation_history: list[dict[str, Any]]
    detected_intent: str
    selected_agent_id: str
    delegated_task: dict[str, Any]
    retrieved_context: Optional[str]
    shared_citations: list[dict[str, Any]]
    agent_result: dict[str, Any]
    execution_status: str
    final_response: str
    error: Optional[str]
    # Optional routing hints from API request
    guideline_id: Optional[str]
    audit_run_id: Optional[str]
    mode: Optional[str]
    shared_knowledge_scope: Optional[str]
    requested_agent_id: Optional[str]
    # Audit URL validation gate & pending audit state (checkpointed per thread)
    validated_audit_url: Optional[str]
    url_validation_status: Optional[str]
    url_validation_error: Optional[str]
    pending_audit_request: Optional[str]
    pending_audit_user_id: Optional[str]
    pending_audit_workspace_id: Optional[str]
    # Aggregated response metadata
    intent: Optional[str]
    sources: list[dict[str, Any]]
    citations: list[dict[str, Any]]
    document_citations: list[dict[str, Any]]


def orchestrate_intent(state: OrchestratorState) -> dict[str, Any]:
    """
    Identify user intent and select an enabled specialist agent from AgentRegistry.

    Extension point: Future specialist agents registered in `agent_registry` are
    discovered dynamically via `get_available_agents()` without rewriting this graph.
    """
    question = (state.get("user_message") or "").strip()
    if not question:
        return {
            "execution_status": "failed",
            "error": "User message cannot be empty.",
            "detected_intent": "invalid",
        }

    available = agent_registry.get_available_agents()
    available_ids = {a.agent_id for a in available}

    requested_id = state.get("requested_agent_id")
    raw_mode = (state.get("mode") or "chat").strip().lower()
    mode = "audit" if raw_mode == "audit" else "chat"
    if requested_id and requested_id in available_ids:
        selected_id = requested_id
        detected_intent = f"delegated:{requested_id}"
    elif state.get("guideline_id"):
        selected_id = "digital_audit"
        detected_intent = "audit_guideline_workflow" if mode == "audit" else "guideline_workflow"
    elif mode == "audit":
        selected_id = "digital_audit" if "digital_audit" in available_ids else (
            available[0].agent_id if available else ""
        )
        detected_intent = "audit_execution"
    else:
        selected_id = "digital_audit" if "digital_audit" in available_ids else (
            available[0].agent_id if available else ""
        )
        detected_intent = "audit_copilot"

    if not selected_id:
        return {
            "execution_status": "failed",
            "error": "No enabled specialist agents are registered.",
            "detected_intent": detected_intent,
        }

    return {
        "detected_intent": detected_intent,
        "selected_agent_id": selected_id,
        "execution_status": "routing",
    }


def _route_after_intent(state: OrchestratorState) -> str:
    if state.get("execution_status") == "failed":
        return "aggregate_response"
    mode = (state.get("mode") or "chat").strip().lower()
    if mode == "audit":
        return "validate_audit_url"
    if state.get("shared_knowledge_scope"):
        return "retrieve_shared_context"
    return "delegate_to_specialist"


def validate_audit_url(state: OrchestratorState) -> dict[str, Any]:
    """
    Mandatory URL validation gate for Audit mode before Digital Audit Agent delegation.
    Extracts URL, validates syntax/protocol, enforces SSRF policy, and manages pending audit state.
    """
    question = (state.get("user_message") or "").strip()
    status, normalized_url, err_msg = validate_audit_url_input(question)

    has_matching_pending = (
        bool(state.get("pending_audit_request"))
        and state.get("pending_audit_user_id") == state.get("user_id")
        and state.get("pending_audit_workspace_id") == state.get("workspace_id")
    )

    if status == "missing":
        pending_req = state.get("pending_audit_request") if has_matching_pending else question
        return {
            "url_validation_status": "missing",
            "validated_audit_url": None,
            "url_validation_error": None,
            "pending_audit_request": pending_req,
            "pending_audit_user_id": state.get("user_id"),
            "pending_audit_workspace_id": state.get("workspace_id"),
        }

    if status == "invalid":
        pending_req = state.get("pending_audit_request") if has_matching_pending else question
        return {
            "url_validation_status": "invalid",
            "validated_audit_url": None,
            "url_validation_error": err_msg or "Invalid or blocked URL.",
            "pending_audit_request": pending_req,
            "pending_audit_user_id": state.get("user_id"),
            "pending_audit_workspace_id": state.get("workspace_id"),
        }

    # status == "approved"
    effective_question = question
    if has_matching_pending and state.get("pending_audit_request"):
        prior_req = str(state["pending_audit_request"]).strip()
        if prior_req and prior_req != question:
            effective_question = f"{prior_req}\nTarget URL: {normalized_url}"

    return {
        "user_message": effective_question,
        "url_validation_status": "approved",
        "validated_audit_url": normalized_url,
        "url_validation_error": None,
        "pending_audit_request": None,
        "pending_audit_user_id": None,
        "pending_audit_workspace_id": None,
    }


def _route_after_url_validation(state: OrchestratorState) -> str:
    if state.get("url_validation_status") != "approved":
        return "url_clarification_response"
    if state.get("shared_knowledge_scope"):
        return "retrieve_shared_context"
    return "delegate_to_specialist"


def url_clarification_response(state: OrchestratorState) -> dict[str, Any]:
    """
    Return a conversational URL clarification or security rejection without invoking
    Digital Audit Agent, crawler, or browser automation.
    """
    status = state.get("url_validation_status")
    if status == "missing":
        answer = "Please provide the website URL you want me to audit before I proceed."
        intent = "audit_url_required"
    else:
        reason = state.get("url_validation_error") or "Invalid or blocked URL."
        answer = (
            f"I cannot audit that target because the URL is invalid or blocked by security policy "
            f"({reason}). Please provide a valid public HTTP or HTTPS website URL."
        )
        intent = "audit_url_invalid"

    conv_id = state.get("conversation_id") or state.get("thread_id") or ""
    tid = state.get("thread_id") or ensure_thread_id(None)
    user_msg_id = state.get("message_id") or generate_uuid7()
    asst_msg_id = state.get("assistant_message_id") or generate_uuid7()

    try:
        conversation_store.ensure_conversation(
            conversation_id=conv_id,
            thread_id=tid,
            workspace_id=state.get("workspace_id"),
            user_id=state.get("user_id"),
        )
        conversation_store.append_message(
            message_id=user_msg_id,
            conversation_id=conv_id,
            thread_id=tid,
            role="user",
            content=state.get("user_message") or "",
            message_type="chat",
            workspace_id=state.get("workspace_id"),
            user_id=state.get("user_id"),
            guideline_id=state.get("guideline_id"),
        )
        conversation_store.append_message(
            message_id=asst_msg_id,
            conversation_id=conv_id,
            thread_id=tid,
            role="assistant",
            content=answer,
            message_type="chat",
            workspace_id=state.get("workspace_id"),
            user_id=state.get("user_id"),
            guideline_id=state.get("guideline_id"),
        )
    except Exception:
        # Keep response flowing even if optional persistence store is mocked/unavailable
        pass

    return {
        "agent_result": {
            "agent_id": "main_orchestrator",
            "status": "completed",
            "answer": answer,
            "intent": intent,
            "sources": [],
            "citations": [],
            "document_citations": [],
        },
        "execution_status": "completed",
    }


def retrieve_shared_context(state: OrchestratorState) -> dict[str, Any]:
    """
    Orchestrator-level shared RAG retrieval node.

    Demonstrates that the Main Orchestrator consumes `shared_rag_service` directly
    for workspace/user/project knowledge without passing through Digital Audit Agent.
    """
    raw_scope = state.get("shared_knowledge_scope") or KnowledgeScope.WORKSPACE.value
    try:
        scope = KnowledgeScope(raw_scope)
    except ValueError:
        scope = KnowledgeScope.WORKSPACE

    try:
        res = shared_rag_service.retrieve(
            RetrievalRequest(
                query=state["user_message"],
                scope=scope,
                user_id=state.get("user_id") if scope == KnowledgeScope.USER else None,
                workspace_id=state.get("workspace_id"),
                conversation_id=(
                    state.get("conversation_id")
                    if scope == KnowledgeScope.CONVERSATION_ATTACHMENT
                    else None
                ),
                top_k=5,
                include_context_block=True,
            )
        )
        return {
            "retrieved_context": res.context_text or None,
            "shared_citations": res.citations,
        }
    except Exception as exc:
        return {
            "execution_status": "failed",
            "error": str(exc),
        }


def _route_after_rag(state: OrchestratorState) -> str:
    if state.get("execution_status") == "failed":
        return "aggregate_response"
    return "delegate_to_specialist"


def delegate_to_specialist(state: OrchestratorState) -> dict[str, Any]:
    """
    Explicitly map OrchestratorState -> AgentTask and invoke the selected specialist subgraph.
    """
    target_id = state.get("selected_agent_id") or "digital_audit"
    task = AgentTask(
        task_id=generate_uuid7(),
        agent_id=target_id,
        user_id=state.get("user_id"),
        workspace_id=state.get("workspace_id"),
        conversation_id=state["conversation_id"],
        thread_id=state["thread_id"],
        message_id=state.get("message_id"),
        assistant_message_id=state.get("assistant_message_id"),
        question=state["user_message"],
        guideline_id=state.get("guideline_id"),
        audit_run_id=state.get("audit_run_id"),
        mode="audit" if (state.get("mode") or "").strip().lower() == "audit" else "chat",
        validated_url=state.get("validated_audit_url"),
        conversation_history=state.get("conversation_history") or [],
        retrieved_context=state.get("retrieved_context"),
        shared_citations=state.get("shared_citations") or [],
    )
    delegation = DelegationRequest(
        target_agent_id=target_id,
        detected_intent=state.get("detected_intent") or "audit_copilot",
        task=task,
    )

    agent_registry.validate_agent_input(target_id, delegation.task)
    entry = agent_registry.get_agent(target_id)
    if entry is None:
        return {
            "execution_status": "failed",
            "error": f"Specialist agent '{target_id}' not found.",
        }

    if target_id == "digital_audit":
        from app.agents.audit_agent import invoke_digital_audit_subgraph

        agent_res = invoke_digital_audit_subgraph(delegation.task)
    else:
        # Generic subgraph invocation contract for any future registered specialist agent
        raw_out = entry.graph.invoke(delegation.task.model_dump())
        if isinstance(raw_out, AgentResult):
            agent_res = raw_out
        else:
            agent_res = AgentResult(
                agent_id=target_id,
                status=raw_out.get("status", "completed"),
                answer=raw_out.get("answer", ""),
                intent=raw_out.get("intent"),
                sources=raw_out.get("sources", []),
                citations=raw_out.get("citations", []),
                document_citations=raw_out.get("document_citations", []),
                error=raw_out.get("error"),
            )

    return {
        "delegated_task": delegation.task.model_dump(),
        "agent_result": agent_res.model_dump(),
        "execution_status": agent_res.status,
    }


def aggregate_response(state: OrchestratorState) -> dict[str, Any]:
    """Aggregate specialist AgentResult or orchestrator error into the final response."""
    if state.get("execution_status") == "failed" and state.get("error"):
        return {
            "final_response": "",
            "execution_status": "failed",
        }

    res_dict = state.get("agent_result") or {}
    return {
        "final_response": res_dict.get("answer") or "",
        "intent": res_dict.get("intent") or state.get("detected_intent"),
        "sources": res_dict.get("sources") or [],
        "citations": res_dict.get("citations") or state.get("shared_citations") or [],
        "document_citations": res_dict.get("document_citations") or [],
        "execution_status": res_dict.get("status") or "completed",
    }


# Build and compile the single top-level Main Orchestrator graph
orchestrator_builder = StateGraph(OrchestratorState)
orchestrator_builder.add_node("orchestrate_intent", orchestrate_intent)
orchestrator_builder.add_node("validate_audit_url", validate_audit_url)
orchestrator_builder.add_node("url_clarification_response", url_clarification_response)
orchestrator_builder.add_node("retrieve_shared_context", retrieve_shared_context)
orchestrator_builder.add_node("delegate_to_specialist", delegate_to_specialist)
orchestrator_builder.add_node("aggregate_response", aggregate_response)

orchestrator_builder.add_edge(START, "orchestrate_intent")
orchestrator_builder.add_conditional_edges(
    "orchestrate_intent",
    _route_after_intent,
    {
        "validate_audit_url": "validate_audit_url",
        "retrieve_shared_context": "retrieve_shared_context",
        "delegate_to_specialist": "delegate_to_specialist",
        "aggregate_response": "aggregate_response",
    },
)
orchestrator_builder.add_conditional_edges(
    "validate_audit_url",
    _route_after_url_validation,
    {
        "url_clarification_response": "url_clarification_response",
        "retrieve_shared_context": "retrieve_shared_context",
        "delegate_to_specialist": "delegate_to_specialist",
    },
)
orchestrator_builder.add_edge("url_clarification_response", "aggregate_response")
orchestrator_builder.add_conditional_edges(
    "retrieve_shared_context",
    _route_after_rag,
    {
        "delegate_to_specialist": "delegate_to_specialist",
        "aggregate_response": "aggregate_response",
    },
)
orchestrator_builder.add_edge("delegate_to_specialist", "aggregate_response")
orchestrator_builder.add_edge("aggregate_response", END)

orchestrator_graph = orchestrator_builder.compile(checkpointer=checkpoint_saver)


def run_orchestrator(
    question: str,
    thread_id: Optional[str] = None,
    guideline_id: Optional[str] = None,
    workspace_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    message_id: Optional[str] = None,
    audit_run_id: Optional[str] = None,
    user_id: Optional[str] = None,
    requested_agent_id: Optional[str] = None,
    shared_knowledge_scope: Optional[str] = None,
    mode: Optional[str] = "chat",
) -> dict[str, Any]:
    """Single top-level conversational entry point invoked by FastAPI `/api/audit/chat`."""
    if not question or not question.strip():
        raise ValueError("Question cannot be empty.")

    # Ensure Digital Audit Agent is registered at startup/invocation time
    import app.agents.audit_agent  # noqa: F401

    tid = ensure_thread_id(thread_id)
    conv_id = (conversation_id or "").strip() or tid
    msg_id = (message_id or "").strip() or generate_uuid7()
    asst_id = generate_uuid7()
    normalized_mode = "audit" if (mode or "").strip().lower() == "audit" else "chat"

    with thread_context(tid):
        result = orchestrator_graph.invoke(
            {
                "user_id": user_id,
                "workspace_id": workspace_id,
                "conversation_id": conv_id,
                "thread_id": tid,
                "message_id": msg_id,
                "assistant_message_id": asst_id,
                "user_message": question,
                "conversation_history": [],
                "guideline_id": guideline_id,
                "audit_run_id": audit_run_id,
                "mode": normalized_mode,
                "requested_agent_id": requested_agent_id,
                "shared_knowledge_scope": shared_knowledge_scope,
                "validated_audit_url": None,
                "url_validation_status": None,
                "url_validation_error": None,
                "shared_citations": [],
                "sources": [],
                "citations": [],
                "document_citations": [],
            },
            config={
                "configurable": {"thread_id": tid},
                "run_name": "main_orchestrator_langgraph",
                "metadata": {
                    "orchestrator": "main_orchestrator",
                    "thread_id": tid,
                    "conversation_id": conv_id,
                    "mode": normalized_mode,
                    **({"guideline_id": guideline_id} if guideline_id else {}),
                },
            },
        )

    if result.get("execution_status") == "failed" and result.get("error"):
        raise ValueError(result["error"])

    return {
        "answer": result.get("final_response") or "",
        "conversation_id": conv_id,
        "thread_id": tid,
        "message_id": asst_id,
        "guideline_id": guideline_id,
        "intent": result.get("intent"),
        "selected_agent_id": result.get("selected_agent_id"),
        "requires_url": result.get("url_validation_status") in ("missing", "invalid"),
        "validated_url": result.get("validated_audit_url"),
        "sources": result.get("sources") or [],
        "citations": result.get("citations") or [],
        "document_citations": result.get("document_citations") or [],
    }
