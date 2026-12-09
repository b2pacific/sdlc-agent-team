from __future__ import annotations
"""
Text chunker — splits documents into overlapping word-window chunks.

Uses word-count approximation (1 word ≈ 1.3 tokens on average) so we
avoid importing a heavy tokenizer. For a personal knowledge base this
precision is sufficient.
"""


def chunk_text(text: str, chunk_size: int = 800, overlap: int = 100) -> list[str]:
    """
    Split text into overlapping chunks of approximately `chunk_size` words.

    Args:
        text:       Input text (already extracted from source).
        chunk_size: Target number of words per chunk.
        overlap:    Number of words to repeat at the start of each subsequent chunk.

    Returns:
        List of text chunk strings.
    """
    if not text or not text.strip():
        return []

    words = text.split()
    if len(words) <= chunk_size:
        return [text]

    chunks = []
    start = 0
    while start < len(words):
        end = min(start + chunk_size, len(words))
        chunk = " ".join(words[start:end])
        chunks.append(chunk)
        if end == len(words):
            break
        start += chunk_size - overlap

    return chunks
