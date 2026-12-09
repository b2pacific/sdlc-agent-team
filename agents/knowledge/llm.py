from __future__ import annotations
"""
Knowledge LLM — generates RAG answers from retrieved chunks.
"""
import logging

from utils.llm_client import call_llm
from utils.model_router import model_for

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = """You are a knowledgeable assistant answering questions from a personal knowledge base.
Use ONLY the provided context chunks to answer. If the context does not contain the answer, say so.
Be concise and direct. Cite the source document when relevant."""


def generate_answer(query: str, chunks: list[str], sources: list[str]) -> str:
    """
    Generate an answer to `query` using the provided context chunks.

    Args:
        query:   The user's question.
        chunks:  Ordered list of retrieved text chunks (most relevant first).
        sources: Document titles/URLs corresponding to each chunk.

    Returns:
        LLM-generated answer string.
    """
    if not chunks:
        return "No relevant information found in the knowledge base."

    context_parts = []
    for i, (chunk, source) in enumerate(zip(chunks, sources), 1):
        context_parts.append(f"[{i}] Source: {source}\n{chunk}")

    context = "\n\n---\n\n".join(context_parts)

    return call_llm(
        [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"Context:\n{context}\n\nQuestion: {query}",
            },
        ],
        model=model_for("knowledge"),
        agent="knowledge",
    ).strip()
