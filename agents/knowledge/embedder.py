from __future__ import annotations
"""
Embedder — wraps OpenAI's embeddings API.

Batches requests to stay within the 100-input-per-call limit and returns
embeddings in the same order as the input texts.
"""
import logging
import math

from openai import OpenAI
from config import OPENAI_API_KEY, KNOWLEDGE_EMBEDDING_MODEL

logger = logging.getLogger(__name__)

_client = OpenAI(api_key=OPENAI_API_KEY)

_BATCH_SIZE = 100  # OpenAI max inputs per embeddings call


def embed(texts: list[str]) -> list[list[float]]:
    """
    Return a list of embedding vectors, one per input text.
    Preserves input order; batches internally.
    """
    if not texts:
        return []

    results: list[list[float]] = []
    num_batches = math.ceil(len(texts) / _BATCH_SIZE)

    for i in range(num_batches):
        batch = texts[i * _BATCH_SIZE: (i + 1) * _BATCH_SIZE]
        response = _client.embeddings.create(
            model=KNOWLEDGE_EMBEDDING_MODEL,
            input=batch,
        )
        # Response data is sorted by index
        batch_vectors = [item.embedding for item in sorted(response.data, key=lambda x: x.index)]
        results.extend(batch_vectors)
        logger.debug(f"Embedded batch {i + 1}/{num_batches} ({len(batch)} texts)")

    return results


def embed_one(text: str) -> list[float]:
    """Convenience wrapper for a single text."""
    vectors = embed([text])
    return vectors[0] if vectors else []


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two embedding vectors."""
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)
