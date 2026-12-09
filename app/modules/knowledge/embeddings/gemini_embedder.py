"""Gemini Embedding 2 client wrapper using the official google-genai SDK."""
import os
from typing import Optional
from google import genai
from google.genai import types


class EmbeddingServiceError(RuntimeError):
    """Raised when the Gemini embedding API is unavailable or returns invalid vectors."""


class GeminiEmbedder:
    """Generates document and query embeddings via Google Gemini Embedding 2."""

    def __init__(
        self,
        *,
        model: str = "gemini-embedding-2",
        dimensions: int = 768,
        api_key: Optional[str] = None,
    ):
        self.model = model
        self.dimensions = int(dimensions)
        self._api_key = api_key if api_key is not None else os.getenv("GOOGLE_API_KEY", "").strip()
        self._client: Optional[genai.Client] = None

    def _get_client(self) -> genai.Client:
        if self._client is None:
            key = self._api_key or os.getenv("GOOGLE_API_KEY", "").strip()
            if not key:
                raise EmbeddingServiceError("GOOGLE_API_KEY is not configured for embeddings.")
            self._client = genai.Client(api_key=key)
        return self._client

    def _validate_vectors(self, embeddings: list[list[float]]) -> list[list[float]]:
        for idx, vec in enumerate(embeddings):
            if len(vec) != self.dimensions:
                raise EmbeddingServiceError(
                    f"Embedding dimension mismatch at index {idx}: expected {self.dimensions}, got {len(vec)}."
                )
        return embeddings

    def embed_documents(self, texts: list[str], batch_size: int = 50) -> list[list[float]]:
        """Generate RETRIEVAL_DOCUMENT embeddings for a list of text chunks."""
        if not texts:
            return []
        client = self._get_client()
        all_vectors: list[list[float]] = []

        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            content_items = [
                types.Content(parts=[types.Part.from_text(text=chunk_text)])
                for chunk_text in batch
            ]
            try:
                response = client.models.embed_content(
                    model=self.model,
                    contents=content_items,
                    config=types.EmbedContentConfig(
                        task_type="RETRIEVAL_DOCUMENT",
                        output_dimensionality=self.dimensions,
                    ),
                )
            except Exception as exc:
                raise EmbeddingServiceError(f"Gemini document embedding request failed: {exc}") from exc

            raw_embeddings = getattr(response, "embeddings", None) or []
            if len(raw_embeddings) != len(batch):
                raise EmbeddingServiceError(
                    f"Expected {len(batch)} embeddings from Gemini, received {len(raw_embeddings)}."
                )
            batch_vectors = [list(item.values) for item in raw_embeddings]
            self._validate_vectors(batch_vectors)
            all_vectors.extend(batch_vectors)

        return all_vectors

    def embed_query(self, query: str) -> list[float]:
        """Generate a RETRIEVAL_QUERY embedding for a user question."""
        cleaned = query.strip()
        if not cleaned:
            raise EmbeddingServiceError("Query text cannot be empty.")
        client = self._get_client()
        try:
            response = client.models.embed_content(
                model=self.model,
                contents=types.Content(parts=[types.Part.from_text(text=cleaned)]),
                config=types.EmbedContentConfig(
                    task_type="RETRIEVAL_QUERY",
                    output_dimensionality=self.dimensions,
                ),
            )
        except Exception as exc:
            raise EmbeddingServiceError(f"Gemini query embedding request failed: {exc}") from exc

        raw_embeddings = getattr(response, "embeddings", None) or []
        if not raw_embeddings:
            raise EmbeddingServiceError("Gemini returned no embedding for query.")
        vec = list(raw_embeddings[0].values)
        self._validate_vectors([vec])
        return vec
