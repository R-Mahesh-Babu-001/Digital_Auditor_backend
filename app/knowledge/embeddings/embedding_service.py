"""Shared embedding service reusing the existing Google Gemini Embedding 2 client."""
from app.modules.knowledge.config import KnowledgeConfig
from app.modules.knowledge.embeddings.gemini_embedder import EmbeddingServiceError, GeminiEmbedder


class SharedEmbeddingService(GeminiEmbedder):
    """
    Project-wide embedding service backed by the existing GeminiEmbedder configuration.

    All agents and backend services share this embedding abstraction rather than
    instantiating separate embedding models per agent.
    """

    @classmethod
    def from_config(cls, config: KnowledgeConfig | None = None) -> "SharedEmbeddingService":
        cfg = config or KnowledgeConfig.from_env()
        return cls(
            model=cfg.gemini_embedding_model,
            dimensions=cfg.gemini_embedding_dimensions,
        )


__all__ = ["EmbeddingServiceError", "GeminiEmbedder", "SharedEmbeddingService"]
