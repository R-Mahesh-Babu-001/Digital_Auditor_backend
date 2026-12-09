"""
Agent Registry (`app/agents/registry.py`).

Provides capability-based discovery, input validation, and subgraph lookup for the
Main Orchestrator. Future specialist agents can be registered here without modifying
the Main Orchestrator's core execution graph.
"""
from dataclasses import dataclass
from typing import Any, Optional

from app.agents.contracts import AgentMetadata, AgentTask


@dataclass
class RegisteredAgent:
    """Internal registry entry binding AgentMetadata to its compiled LangGraph subgraph."""

    metadata: AgentMetadata
    graph: Any
    rag_service: Any = None


class AgentRegistry:
    """Centralized registry of specialist LangGraph subgraphs."""

    def __init__(self):
        self._agents: dict[str, RegisteredAgent] = {}

    def register_agent(
        self,
        *,
        metadata: AgentMetadata,
        graph: Any,
        rag_service: Any = None,
        overwrite: bool = True,
    ) -> AgentMetadata:
        """
        Register a specialist LangGraph subgraph.

        `rag_service` is injected as a reusable shared dependency; the registry
        itself never owns or duplicates RAG infrastructure.
        """
        if not overwrite and metadata.agent_id in self._agents:
            raise ValueError(f"Agent '{metadata.agent_id}' is already registered.")
        self._agents[metadata.agent_id] = RegisteredAgent(
            metadata=metadata,
            graph=graph,
            rag_service=rag_service,
        )
        return metadata

    def get_agent(self, agent_id: str) -> Optional[RegisteredAgent]:
        return self._agents.get(agent_id)

    def list_agents(self) -> list[AgentMetadata]:
        return [entry.metadata for entry in self._agents.values()]

    def get_available_agents(self) -> list[AgentMetadata]:
        return [entry.metadata for entry in self._agents.values() if entry.metadata.enabled]

    def validate_agent_input(self, agent_id: str, task: AgentTask) -> AgentTask:
        """Validate that the target agent exists, is enabled, and receives a valid AgentTask."""
        entry = self._agents.get(agent_id)
        if entry is None:
            raise LookupError(f"Agent '{agent_id}' is not registered.")
        if not entry.metadata.enabled:
            raise RuntimeError(f"Agent '{agent_id}' is currently disabled.")
        if not task.question or not task.question.strip():
            raise ValueError("AgentTask.question cannot be empty.")
        return task

    def unregister_agent(self, agent_id: str) -> bool:
        return self._agents.pop(agent_id, None) is not None

agent_registry = AgentRegistry()
