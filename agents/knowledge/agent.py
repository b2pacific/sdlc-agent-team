from __future__ import annotations
"""
Knowledge Agent — personal second brain.

Ingests documents (text/markdown/PDF/URL), chunks them, embeds them with
OpenAI's text-embedding-3-small, and stores them in SQLite. At query time
performs cosine similarity search over all chunks and uses an LLM to
synthesise a RAG answer.

Actions:
  ingest(source_type, source_path)  -> KnowledgeIngestResult
  query(query_text)                 -> KnowledgeQueryResult
  delete(doc_id)                    -> KnowledgeIngestResult (success flag)
  list()                            -> KnowledgeQueryResult (sources field only)
"""
import hashlib
import logging
import uuid
from pathlib import Path

from config import KNOWLEDGE_CHUNK_SIZE, KNOWLEDGE_CHUNK_OVERLAP, KNOWLEDGE_TOP_K
from db.manager import DatabaseManager
from utils.result_types import KnowledgeIngestResult, KnowledgeQueryResult
from utils.tool_runner import ToolRunner
from .chunker import chunk_text
from .embedder import cosine_similarity, embed, embed_one
from .llm import generate_answer

logger = logging.getLogger(__name__)

_tool_runner = ToolRunner()


class KnowledgeAgent:
    def __init__(self, db: DatabaseManager):
        self._db = db

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def run(self, action: str, **kwargs):
        if action == "ingest":
            return self._ingest(
                source_type=kwargs["source_type"],
                source_path=kwargs["source_path"],
                title=kwargs.get("title"),
            )
        elif action == "query":
            return self._query(kwargs["query_text"])
        elif action == "delete":
            return self._delete(kwargs["doc_id"])
        elif action == "list":
            return self._list()
        else:
            raise ValueError(f"Unknown knowledge action: {action!r}")

    # ------------------------------------------------------------------
    # Ingest
    # ------------------------------------------------------------------

    def _ingest(self, source_type: str, source_path: str,
                title: str = None) -> KnowledgeIngestResult:
        # 1. Extract raw text
        try:
            text, resolved_title = self._extract_text(source_type, source_path, title)
        except Exception as e:
            logger.error(f"Text extraction failed for {source_path}: {e}")
            return KnowledgeIngestResult(success=False, error=str(e))

        if not text or not text.strip():
            return KnowledgeIngestResult(success=False, error="Empty document after extraction")

        # 2. Dedup by content hash
        content_hash = hashlib.sha256(text.encode()).hexdigest()
        existing = self._db.find_knowledge_document_by_hash(content_hash)
        if existing:
            logger.info(f"Document already ingested (hash match): {existing['id']}")
            chunks = self._db.get_chunks_for_document(existing["id"])
            return KnowledgeIngestResult(
                doc_id=existing["id"],
                title=existing["title"],
                chunks_count=len(chunks),
                success=True,
            )

        # 3. Chunk
        chunks = chunk_text(text, KNOWLEDGE_CHUNK_SIZE, KNOWLEDGE_CHUNK_OVERLAP)
        if not chunks:
            return KnowledgeIngestResult(success=False, error="Chunking produced no output")

        # 4. Embed all chunks
        try:
            embeddings = embed(chunks)
        except Exception as e:
            logger.error(f"Embedding failed: {e}")
            return KnowledgeIngestResult(success=False, error=f"Embedding failed: {e}")

        # 5. Persist document + chunks
        doc_id = f"doc-{uuid.uuid4().hex[:12]}"
        self._db.create_knowledge_document(
            doc_id=doc_id,
            title=resolved_title,
            source_type=source_type,
            source_path=source_path,
            content_hash=content_hash,
            metadata={},
        )

        for idx, (chunk_text_str, embedding) in enumerate(zip(chunks, embeddings)):
            chunk_id = f"chunk-{doc_id}-{idx}"
            self._db.create_knowledge_chunk(
                chunk_id=chunk_id,
                doc_id=doc_id,
                content=chunk_text_str,
                embedding=embedding,
                chunk_index=idx,
                token_count=len(chunk_text_str.split()),
            )

        logger.info(
            f"Ingested '{resolved_title}' ({source_type}) → {len(chunks)} chunks, doc_id={doc_id}"
        )
        return KnowledgeIngestResult(
            doc_id=doc_id,
            title=resolved_title,
            chunks_count=len(chunks),
            success=True,
        )

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def _query(self, query_text: str) -> KnowledgeQueryResult:
        all_chunks = self._db.get_all_knowledge_chunks()
        if not all_chunks:
            return KnowledgeQueryResult(
                answer="The knowledge base is empty. Ingest some documents first.",
                sources=[],
                chunks=[],
            )

        # Embed the query
        try:
            query_embedding = embed_one(query_text)
        except Exception as e:
            return KnowledgeQueryResult(
                answer=f"Embedding failed: {e}", sources=[], chunks=[]
            )

        # Score all chunks
        scored = []
        for chunk in all_chunks:
            score = cosine_similarity(query_embedding, chunk["embedding"])
            scored.append((score, chunk))

        scored.sort(key=lambda x: x[0], reverse=True)
        top_k = scored[:KNOWLEDGE_TOP_K]

        if not top_k:
            return KnowledgeQueryResult(
                answer="No relevant chunks found.", sources=[], chunks=[]
            )

        # Resolve document titles for each chunk
        doc_cache: dict[str, dict] = {}
        top_texts = []
        top_sources = []
        for _score, chunk in top_k:
            doc_id = chunk["doc_id"]
            if doc_id not in doc_cache:
                doc = self._db.get_knowledge_document(doc_id)
                doc_cache[doc_id] = doc or {}
            doc = doc_cache[doc_id]
            source = doc.get("title") or doc.get("source_path") or doc_id
            top_texts.append(chunk["content"])
            top_sources.append(source)

        # Generate RAG answer
        try:
            answer = generate_answer(query_text, top_texts, top_sources)
        except Exception as e:
            answer = f"Answer generation failed: {e}"

        return KnowledgeQueryResult(
            answer=answer,
            sources=list(dict.fromkeys(top_sources)),  # deduplicated, order preserved
            chunks=top_texts,
        )

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------

    def _delete(self, doc_id: str) -> KnowledgeIngestResult:
        doc = self._db.get_knowledge_document(doc_id)
        if not doc:
            return KnowledgeIngestResult(
                doc_id=doc_id, success=False, error=f"Document {doc_id} not found"
            )
        self._db.delete_knowledge_document(doc_id)
        logger.info(f"Deleted knowledge document {doc_id}")
        return KnowledgeIngestResult(doc_id=doc_id, title=doc.get("title", ""), success=True)

    # ------------------------------------------------------------------
    # List
    # ------------------------------------------------------------------

    def _list(self) -> KnowledgeQueryResult:
        docs = self._db.list_knowledge_documents()
        sources = [
            f"{d['title']} ({d['source_type']}: {d['source_path']})" for d in docs
        ]
        return KnowledgeQueryResult(
            answer=f"{len(docs)} document(s) in knowledge base.",
            sources=sources,
            chunks=[],
        )

    # ------------------------------------------------------------------
    # Text extraction helpers
    # ------------------------------------------------------------------

    def _extract_text(self, source_type: str, source_path: str,
                      title: str = None) -> tuple[str, str]:
        """
        Returns (text, resolved_title).
        """
        if source_type == "url":
            result = _tool_runner.execute("fetch_url", {"url": source_path, "max_chars": 0})
            if "error" in result:
                raise RuntimeError(result["error"])
            text = result.get("content", "")
            resolved_title = title or source_path
            return text, resolved_title

        elif source_type == "file":
            path = Path(source_path)
            if not path.exists():
                raise FileNotFoundError(f"File not found: {source_path}")

            suffix = path.suffix.lower()
            if suffix == ".pdf":
                text = self._extract_pdf(path)
            else:
                # Plain text / markdown / any text file
                text = path.read_text(errors="replace")

            resolved_title = title or path.name
            return text, resolved_title

        else:
            raise ValueError(f"Unsupported source_type: {source_type!r}. Use 'file' or 'url'.")

    @staticmethod
    def _extract_pdf(path: Path) -> str:
        try:
            import pypdf
        except ImportError:
            raise ImportError(
                "pypdf is required for PDF ingestion. Run: pip install pypdf"
            )
        reader = pypdf.PdfReader(str(path))
        pages = []
        for page in reader.pages:
            page_text = page.extract_text()
            if page_text:
                pages.append(page_text)
        return "\n\n".join(pages)
