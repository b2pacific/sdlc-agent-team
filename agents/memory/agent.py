from __future__ import annotations
import json
import logging
from db.manager import DatabaseManager
from utils.retry import retry
from utils.result_types import MemoryEntry, MemoryStoreResult, MemoryQueryResult
from agents.memory.llm import extract_learnings, summarize_memories
from config import MEMORY_SUMMARIZE_THRESHOLD, MEMORY_MAX_QUERY_RESULTS

logger = logging.getLogger(__name__)


class MemoryAgent:
    def __init__(self, db: DatabaseManager):
        self._db = db

    def run(self, action: str, **kwargs):
        if action == "store":
            return self._store(
                kwargs["task"],
                kwargs.get("pipeline_result", {}),
                kwargs.get("stage_outputs", {}),
            )
        elif action == "query":
            return self._query(
                kwargs.get("keywords", []),
                memory_type=kwargs.get("memory_type"),
                limit=kwargs.get("limit", MEMORY_MAX_QUERY_RESULTS),
                min_score=kwargs.get("min_score", 0.0),
            )
        elif action == "summarize":
            return self._summarize()
        else:
            raise ValueError(f"Unknown memory action: {action}")

    def _store(self, task: dict, pipeline_result: dict,
               stage_outputs: dict) -> MemoryStoreResult:
        try:
            raw = retry(lambda: extract_learnings(task, pipeline_result, stage_outputs))
        except Exception as e:
            logger.warning(f"Memory extraction LLM failed: {e}")
            return MemoryStoreResult(stored_count=0)

        entries = []
        for m in raw.get("memories", []):
            try:
                self._db.store_memory(
                    memory_type=m["memory_type"],
                    category=m["category"],
                    content=m["content"],
                    tags=m.get("tags", []),
                    source_task_id=task.get("task_id", ""),
                )
                entries.append(MemoryEntry(
                    memory_type=m["memory_type"],
                    category=m["category"],
                    content=m["content"],
                    tags=m.get("tags", []),
                    source_task_id=task.get("task_id", ""),
                ))
            except Exception as e:
                logger.warning(f"Failed to store memory entry: {e}")

        logger.info(f"Stored {len(entries)} memories for task {task.get('task_id')}")

        # Trigger summarization if over threshold
        if self._db.get_memory_count() >= MEMORY_SUMMARIZE_THRESHOLD:
            try:
                self._summarize()
            except Exception as e:
                logger.warning(f"Memory summarization failed: {e}")

        return MemoryStoreResult(stored_count=len(entries), memories=entries)

    def _query(self, keywords: list, memory_type: str = None,
               limit: int = None, min_score: float = 0.0) -> MemoryQueryResult:
        if limit is None:
            limit = MEMORY_MAX_QUERY_RESULTS

        rows = self._db.query_memories(
            keywords, memory_type=memory_type, limit=limit, min_score=min_score
        )
        memories = []
        for r in rows:
            try:
                tags = r["tags_json"]
                if isinstance(tags, str):
                    tags = json.loads(tags)
                memories.append(MemoryEntry(
                    memory_id=r.get("id"),
                    memory_type=r["memory_type"],
                    category=r["category"],
                    content=r["content"],
                    tags=tags,
                    source_task_id=r.get("source_task_id") or "",
                    relevance_score=r.get("relevance_score", 0.0),
                ))
            except Exception as e:
                logger.warning(f"Failed to parse memory row: {e}")

        return MemoryQueryResult(memories=memories)

    def _summarize(self) -> MemoryStoreResult:
        count = self._db.get_memory_count()
        if count < MEMORY_SUMMARIZE_THRESHOLD:
            return MemoryStoreResult(stored_count=0)

        # Fetch oldest low-access memories to condense
        rows = self._db.query_memories(keywords=[], limit=MEMORY_SUMMARIZE_THRESHOLD)
        if not rows:
            return MemoryStoreResult(stored_count=0)

        memories_data = [
            {"content": r["content"], "category": r["category"],
             "memory_type": r["memory_type"]}
            for r in rows
        ]
        try:
            raw = retry(lambda: summarize_memories(memories_data))
        except Exception as e:
            logger.warning(f"Memory summarization LLM failed: {e}")
            return MemoryStoreResult(stored_count=0)

        memory_ids = [r["id"] for r in rows]
        self._db.store_memory_summary(raw.get("summary", ""), memory_ids)
        deleted = self._db.delete_old_memories(older_than_days=0, min_access_count=1)
        logger.info(f"Summarized {len(memory_ids)} memories, deleted {deleted} old ones")
        return MemoryStoreResult(stored_count=1)

    def _store_single(self, memory_type: str, category: str, content: str,
                      tags: list, source_task_id: str = ""):
        """Store a single memory entry without LLM extraction. Used by ReflectionAgent."""
        try:
            self._db.store_memory(
                memory_type=memory_type,
                category=category,
                content=content,
                tags=tags,
                source_task_id=source_task_id,
            )
        except Exception as e:
            logger.warning(f"Failed to store single memory: {e}")
