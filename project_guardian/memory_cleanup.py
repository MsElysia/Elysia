#!/usr/bin/env python3
"""
Memory Cleanup and Optimization
================================
Automatic memory cleanup and consolidation to reduce memory usage
"""

import logging
import json
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional
from pathlib import Path

logger = logging.getLogger(__name__)


def _parse_memory_time(value: Any, fallback: datetime) -> datetime:
    """
    Parse a memory entry's ``time`` into a naive local datetime comparable with
    ``datetime.now()``.

    MemoryCore stamps entries with naive local isoformat, but imported, merged
    or restored records may carry ``Z`` / ``+HH:MM`` offsets. Comparing an
    aware datetime against the naive cutoff raises TypeError, which previously
    aborted the whole cleanup pass. Unparseable or missing values fall back to
    ``fallback`` (treated as recent, i.e. kept).
    """
    if not isinstance(value, str) or not value.strip():
        return fallback
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except Exception:
        return fallback
    if parsed.tzinfo is not None:
        try:
            parsed = parsed.astimezone().replace(tzinfo=None)
        except Exception:
            return fallback
    return parsed


def _memory_priority(memory: Any, default: float = 0.5) -> float:
    """Numeric priority of an entry; malformed or missing values rank as ``default``."""
    try:
        value = float(memory.get("priority", default))
    except (TypeError, ValueError, AttributeError):
        return default
    if value != value:  # NaN never sorts predictably
        return default
    return value


_DOCUMENT_UNIT_CATEGORIES = frozenset({"document_source", "document_chunk"})


def _document_unit_key(memory: Any) -> Optional[str]:
    """
    ``source_id`` of an imported document row, else None.

    ``document_ingestion`` stores one import as several rows that share
    ``metadata.source_id``: receipt rows (``document_source``: started,
    progress, completed/failed; the last one is authoritative) and the text
    rows (``document_chunk``). Only chunks whose source has a *completed*
    receipt are retrievable, and a completed receipt makes a later import of
    the same bytes a no-op.
    """
    try:
        category = memory.get("category")
        if not isinstance(category, str) or category not in _DOCUMENT_UNIT_CATEGORIES:
            return None
        metadata = memory.get("metadata")
        source_id = metadata.get("source_id") if isinstance(metadata, dict) else None
    except AttributeError:
        return None
    return source_id if isinstance(source_id, str) and source_id else None


def _settle_document_units(log: List[Any], kept_ids: set) -> List[str]:
    """
    Remove every row of any imported document that ``kept_ids`` only partly
    retains, mutating ``kept_ids``. Returns the ``source_id`` of every
    document that ends up with no row kept (split ones included).

    A cap that keeps a document's completed receipt but drops some of its
    chunks leaves an import that reports complete, retrieves partial text and
    refuses re-import as a duplicate; keeping chunks without their receipt
    leaves unretrievable rows. Either way the rows are only useful together,
    so a document that does not fit under the cap is removed whole. The
    preserved original under the document library is untouched, and with no
    receipt left the same file imports again normally.
    """
    unit_ids: Dict[str, List[int]] = {}
    for memory in log:
        key = _document_unit_key(memory)
        if key is not None:
            unit_ids.setdefault(key, []).append(id(memory))
    removed: List[str] = []
    for key, ids in unit_ids.items():
        kept = sum(1 for i in ids if i in kept_ids)
        if 0 < kept < len(ids):
            kept_ids.difference_update(ids)
            kept = 0
        if kept == 0:
            removed.append(key)
    return sorted(removed)


def _persist_memory_log(json_mem: Any) -> Optional[bool]:
    """
    Call ``json_mem._save()`` and report the outcome.

    Returns True when the save reported success, False when it reported
    failure or raised (MemoryCore raises RuntimeError on a failed durable
    write or a fenced stale writer), and None when the outcome is unknown
    (legacy ``_save`` returning None, or no ``_save`` at all). None is never
    reported as success.
    """
    save = getattr(json_mem, "_save", None)
    if save is None:
        return None
    try:
        outcome = save()
    except Exception as e:
        logger.warning(f"Memory cleanup save raised: {e}")
        return False
    if outcome is None:
        return None
    return bool(outcome)


def _persistence_blocked(json_mem: Any) -> bool:
    """True when MemoryCore has fenced primary writes until an explicit reload."""
    return bool(getattr(json_mem, "persistence_blocked", False))


class MemoryCleanup:
    """Memory cleanup and optimization utilities"""
    
    def __init__(self, memory_core):
        """
        Initialize MemoryCleanup.
        
        Args:
            memory_core: MemoryCore instance
        """
        self.memory_core = memory_core
    
    def consolidate_memories(self, max_memories: int = 4000, keep_recent_days: int = 30) -> Dict[str, Any]:
        """
        Authoritative cleanup for JSON + vector memory.
        Handles both MemoryCore and EnhancedMemoryCore without causing a second heavy spike.
        """
        # Normalize memory implementations: MemoryCore vs EnhancedMemoryCore
        mem = self.memory_core
        is_enhanced = hasattr(mem, "json_memory") and hasattr(mem, "vector_memory")
        json_mem = mem.json_memory if is_enhanced else mem
        vector_mem = mem.vector_memory if is_enhanced else None

        if hasattr(json_mem, "load_if_needed"):
            json_mem.load_if_needed()
        if vector_mem is not None and hasattr(vector_mem, "load_if_needed"):
            vector_mem.load_if_needed()

        if not hasattr(json_mem, "memory_log"):
            return {
                "action": "error",
                "attempted": True,
                "action_taken": False,
                "no_op_reason": "memory_core_no_memory_log",
                "original_count": 0,
                "final_count": 0,
                "removed": 0,
                "metadata_before": 0,
                "metadata_after": 0,
                "faiss_before": 0,
                "faiss_after": 0,
                "rss_before_mb": 0.0,
                "rss_after_mb": 0.0,
                "vector_rebuild_status": "not_applicable",
                "vector_rebuild_success": False,
                "error": "Memory core does not have memory_log",
            }
        
        original_count = len(json_mem.memory_log)

        # Capture RSS before cleanup (best-effort)
        rss_before_mb: float = 0.0
        try:
            import psutil, os
            proc = psutil.Process(os.getpid())
            rss_before_mb = proc.memory_info().rss / (1024 * 1024)
        except Exception:
            pass
        
        if original_count <= max_memories:
            return {
                "action": "no_action_needed",
                "attempted": True,
                "action_taken": False,
                "no_op_reason": "memory_count_below_threshold",
                "original_count": original_count,
                "final_count": original_count,
                "removed": 0,
                "metadata_before": 0,
                "metadata_after": 0,
                "faiss_before": 0,
                "faiss_after": 0,
                "rss_before_mb": rss_before_mb,
                "rss_after_mb": rss_before_mb,
                "vector_rebuild_status": "not_applicable" if vector_mem is None else "deferred",
                "vector_rebuild_success": vector_mem is None,
                "persisted": None,
                "error": None,
            }

        if _persistence_blocked(json_mem):
            # The primary store is fenced (unreadable history or a stale
            # writer). Removing entries now could not be persisted, so leave
            # the in-memory log exactly as it is.
            return {
                "action": "error",
                "attempted": True,
                "action_taken": False,
                "no_op_reason": "persistence_blocked",
                "original_count": original_count,
                "final_count": original_count,
                "removed": 0,
                "metadata_before": 0,
                "metadata_after": 0,
                "faiss_before": 0,
                "faiss_after": 0,
                "rss_before_mb": rss_before_mb,
                "rss_after_mb": rss_before_mb,
                "vector_rebuild_status": "not_attempted",
                "vector_rebuild_success": False,
                "persisted": False,
                "error": getattr(json_mem, "last_load_error", None) or "memory persistence blocked",
            }
        
        try:
            # Get cutoff date
            now = datetime.now()
            cutoff_date = now - timedelta(days=keep_recent_days)
            
            # Separate memories into categories
            recent_memories = []
            high_priority_memories = []
            old_low_priority = []
            
            original_log = json_mem.memory_log
            parsed_time: Dict[int, datetime] = {}
            for memory in original_log:
                mem_date = _parse_memory_time(memory.get("time", ""), now)
                parsed_time[id(memory)] = mem_date
                
                priority = _memory_priority(memory)
                
                # Keep recent memories (last N days)
                if mem_date >= cutoff_date:
                    recent_memories.append(memory)
                # Keep high priority memories (priority > 0.7)
                elif priority > 0.7:
                    high_priority_memories.append(memory)
                else:
                    old_low_priority.append(memory)
            
            # Combine memories to keep
            memories_to_keep = recent_memories + high_priority_memories
            
            # If still too many, keep the top N by priority. Ties are broken
            # by recency (newest first): a stable sort on priority alone kept
            # the oldest entries of a tier and dropped the newest, so a
            # session's latest writes -- including a correction over its own
            # superseded revision -- were the first to be removed.
            if len(memories_to_keep) > max_memories:
                memories_to_keep.sort(
                    key=lambda x: (_memory_priority(x), parsed_time[id(x)]),
                    reverse=True,
                )
                del memories_to_keep[max_memories:]
            kept_ids = {id(x) for x in memories_to_keep}
            # An imported document's receipt and chunks are only useful
            # together; never leave a "completed" import with missing text.
            documents_removed = _settle_document_units(original_log, kept_ids)
            # Keep the log in its original (append) order: recall_last and
            # history readers rely on position, and the old priority-sorted
            # result left the log scrambled on disk.
            memories_to_keep = [m for m in original_log if id(m) in kept_ids]
            
            # Update JSON memory log
            removed_count = original_count - len(memories_to_keep)
            json_mem.memory_log = memories_to_keep

            # Persist the JSON history before touching the vector index so a
            # failed write leaves JSON (authoritative) and vector consistent.
            # On an explicit failure, restore the in-memory log: the file on
            # disk still holds the full history and must stay the recall source.
            # Reported as action="error" (no_op_reason distinguishes it) because
            # monitoring.py only stops short of _force_trim_memory() on "error".
            persisted = _persist_memory_log(json_mem)
            if persisted is False:
                json_mem.memory_log = original_log
                logger.warning(
                    f"Memory consolidation aborted: save failed; restored {original_count} in-memory memories"
                )
                return {
                    "action": "error",
                    "attempted": True,
                    "action_taken": False,
                    "no_op_reason": "save_failed",
                    "original_count": original_count,
                    "final_count": original_count,
                    "removed": 0,
                    "metadata_before": 0,
                    "metadata_after": 0,
                    "faiss_before": 0,
                    "faiss_after": 0,
                    "rss_before_mb": rss_before_mb,
                    "rss_after_mb": rss_before_mb,
                    "vector_rebuild_status": "not_attempted",
                    "vector_rebuild_success": False,
                    "persisted": False,
                    "error": f"save failed; {removed_count} removals not persisted",
                }

            # Vector reconciliation (EnhancedMemoryCore only)
            from .memory_vector import VECTOR_REBUILD_SAFE_MAX
            metadata_before = 0
            metadata_after = 0
            faiss_before = 0
            faiss_after = 0
            vector_rebuild_status = "not_applicable"
            vector_rebuild_success = True
            vector_error = None

            if vector_mem is not None:
                vector_rebuild_status = "deferred"
                vector_rebuild_success = False
                try:
                    # Before metrics
                    try:
                        metadata_before = len(getattr(vector_mem, "metadata", []) or [])
                    except Exception:
                        metadata_before = 0
                    try:
                        idx = getattr(vector_mem, "index", None)
                        faiss_before = int(idx.ntotal) if idx is not None and hasattr(idx, "ntotal") else 0
                    except Exception:
                        faiss_before = 0

                    kept_count = len(memories_to_keep)
                    if kept_count <= VECTOR_REBUILD_SAFE_MAX:
                        from .memory_vector import VectorMemory  # type: ignore
                        if isinstance(vector_mem, VectorMemory):
                            vector_metrics = vector_mem._reconcile_with_memories(memories_to_keep, VECTOR_REBUILD_SAFE_MAX)
                            metadata_after = vector_metrics.get("metadata_after", metadata_before)
                            faiss_after = vector_metrics.get("faiss_after", faiss_before)
                            vector_rebuild_status = vector_metrics.get("vector_rebuild_status", "rebuilt")
                            vector_rebuild_success = vector_metrics.get("vector_rebuild_success", False)
                            vector_error = vector_metrics.get("error")
                        else:
                            vector_error = "Unknown vector memory implementation; cannot reconcile safely"
                            vector_rebuild_status = "failed"
                            vector_rebuild_success = False
                            try:
                                setattr(vector_mem, "degraded", True)
                                setattr(vector_mem, "rebuild_pending", False)
                            except Exception:
                                pass
                            if hasattr(vector_mem, "record_rebuild_outcome"):
                                vector_mem.record_rebuild_outcome("failed", "unknown vector impl", vector_error[:200])
                    else:
                        # Defer rebuild under pressure / large kept set
                        vector_error = (
                            f"kept set exceeded safe rebuild threshold "
                            f"({kept_count}>{VECTOR_REBUILD_SAFE_MAX}); rebuild deferred"
                        )
                        vector_rebuild_status = "deferred"
                        vector_rebuild_success = False
                        metadata_after = metadata_before
                        faiss_after = faiss_before
                        try:
                            setattr(vector_mem, "degraded", True)
                            setattr(vector_mem, "rebuild_pending", True)
                        except Exception:
                            pass
                        if hasattr(vector_mem, "record_rebuild_outcome"):
                            vector_mem.record_rebuild_outcome(
                                "skipped", f"kept set exceeded safe threshold ({kept_count}>{VECTOR_REBUILD_SAFE_MAX})", None
                            )
                except Exception as e:
                    # Vector reconciliation failed; mark degraded but keep JSON cleanup
                    vector_error = str(e)
                    vector_rebuild_status = "failed"
                    vector_rebuild_success = False
                    metadata_after = metadata_before
                    faiss_after = faiss_before
                    try:
                        setattr(vector_mem, "degraded", True)
                        setattr(vector_mem, "rebuild_pending", False)
                    except Exception:
                        pass
                    if hasattr(vector_mem, "record_rebuild_outcome"):
                        vector_mem.record_rebuild_outcome("failed", "exception", str(e)[:200])

            # Force garbage collection to free memory
            import gc
            gc.collect()

            # Capture RSS after cleanup
            rss_after_mb = rss_before_mb
            try:
                import psutil, os
                proc = psutil.Process(os.getpid())
                rss_after_mb = proc.memory_info().rss / (1024 * 1024)
            except Exception:
                pass
            
            logger.info(f"Memory consolidation: {original_count} -> {len(memories_to_keep)} (removed {removed_count})")
            if documents_removed:
                logger.warning(
                    "Memory consolidation removed %d imported document(s) whole (originals under "
                    "the document library are untouched; re-import restores them): %s",
                    len(documents_removed), ", ".join(documents_removed),
                )
            
            return {
                "action": "consolidated",
                "attempted": True,
                "action_taken": True,
                "no_op_reason": None,
                "original_count": original_count,
                "final_count": len(memories_to_keep),
                "removed": removed_count,
                "documents_removed": documents_removed,
                "metadata_before": metadata_before,
                "metadata_after": metadata_after,
                "faiss_before": faiss_before,
                "faiss_after": faiss_after,
                "rss_before_mb": rss_before_mb,
                "rss_after_mb": rss_after_mb,
                "vector_rebuild_status": vector_rebuild_status,
                "vector_rebuild_success": vector_rebuild_success,
                "persisted": persisted,
                "error": vector_error,
            }
            
        except Exception as e:
            logger.error(f"Error consolidating memories: {e}")
            return {
                "action": "error",
                "attempted": True,
                "action_taken": False,
                "no_op_reason": "consolidation_error",
                "original_count": original_count,
                "final_count": len(getattr(json_mem, "memory_log", []) or []),
                "removed": 0,
                "metadata_before": 0,
                "metadata_after": 0,
                "faiss_before": 0,
                "faiss_after": 0,
                "rss_before_mb": rss_before_mb,
                "rss_after_mb": rss_before_mb,
                "vector_rebuild_status": "failed",
                "vector_rebuild_success": False,
                "persisted": None,
                "error": str(e),
            }
    
    def cleanup_old_memories(self, days: int = 90, min_priority: float = 0.3) -> Dict[str, Any]:
        """
        Remove old low-priority memories.
        
        Args:
            days: Remove memories older than N days
            min_priority: Only remove memories with priority below this
            
        Returns:
            Dictionary with cleanup results
        """
        if not hasattr(self.memory_core, 'memory_log'):
            return {"error": "Memory core does not have memory_log"}
        
        original_log = self.memory_core.memory_log
        original_count = len(original_log)
        if _persistence_blocked(self.memory_core):
            return {
                "action": "error",
                "no_op_reason": "persistence_blocked",
                "original_count": original_count,
                "final_count": original_count,
                "removed": 0,
                "persisted": False,
                "error": getattr(self.memory_core, "last_load_error", None) or "memory persistence blocked",
            }
        now = datetime.now()
        cutoff_date = now - timedelta(days=days)
        
        try:
            kept_memories = []
            removed_memories = []
            
            for memory in original_log:
                priority = memory.get("priority", 0.5)
                mem_date = _parse_memory_time(memory.get("time", ""), now)
                
                # Keep if recent OR high priority
                if mem_date >= cutoff_date or priority >= min_priority:
                    kept_memories.append(memory)
                else:
                    removed_memories.append(memory)
            
            # Update memory log
            self.memory_core.memory_log = kept_memories
            
            persisted = _persist_memory_log(self.memory_core)
            if persisted is False:
                self.memory_core.memory_log = original_log
                logger.warning(
                    f"Memory cleanup aborted: save failed; restored {original_count} in-memory memories"
                )
                return {
                    "action": "error",
                    "no_op_reason": "save_failed",
                    "original_count": original_count,
                    "final_count": original_count,
                    "removed": 0,
                    "persisted": False,
                    "error": f"save failed; {len(removed_memories)} removals not persisted",
                }
            
            logger.info(f"Memory cleanup: {original_count} -> {len(kept_memories)} (removed {len(removed_memories)})")
            
            return {
                "action": "cleaned",
                "original_count": original_count,
                "final_count": len(kept_memories),
                "removed": len(removed_memories),
                "persisted": persisted,
            }
            
        except Exception as e:
            logger.error(f"Error cleaning up memories: {e}")
            return {"error": str(e)}
    
    def get_memory_size_estimate(self) -> Dict[str, Any]:
        """
        Estimate memory usage.
        
        Returns:
            Dictionary with size estimates
        """
        if not hasattr(self.memory_core, 'memory_log'):
            return {"error": "Memory core does not have memory_log"}
        if hasattr(self.memory_core, "get_memory_state"):
            st = self.memory_core.get_memory_state(load_if_needed=False)
            if not st.get("memory_count_authoritative"):
                return {
                    "memory_loaded": False,
                    "memory_count_authoritative": False,
                    "total_memories": None,
                    "current_count": None,
                    "estimated_size_bytes": None,
                    "estimated_size_mb": None,
                    "note": "JSON memory not loaded; history size unknown (not empty)",
                }
        try:
            total_memories = len(self.memory_core.memory_log)
            
            # Estimate size (rough calculation)
            sample_size = 0
            if total_memories > 0:
                sample = json.dumps(self.memory_core.memory_log[:10])
                sample_size = len(sample.encode('utf-8'))
                avg_size_per_memory = sample_size / min(10, total_memories)
            else:
                avg_size_per_memory = 0
            
            estimated_size_bytes = avg_size_per_memory * total_memories
            estimated_size_mb = estimated_size_bytes / (1024 * 1024)
            
            return {
                "total_memories": total_memories,
                "estimated_size_bytes": estimated_size_bytes,
                "estimated_size_mb": round(estimated_size_mb, 2),
                "avg_size_per_memory": round(avg_size_per_memory, 2)
            }
            
        except Exception as e:
            logger.error(f"Error estimating memory size: {e}")
            return {"error": str(e)}


def auto_cleanup_memory(memory_core, memory_threshold: int = 4000) -> Dict[str, Any]:
    """
    Automatically cleanup memory if it exceeds threshold.
    
    Args:
        memory_core: MemoryCore instance
        memory_threshold: Trigger cleanup if memory count exceeds this
        
    Returns:
        Dictionary with cleanup results
    """
    if not hasattr(memory_core, 'memory_log'):
        return {"action": "skipped", "reason": "No memory_log attribute"}
    if hasattr(memory_core, "get_memory_count"):
        current_count = memory_core.get_memory_count(load_if_needed=True)
    else:
        current_count = len(memory_core.memory_log)
    if current_count is None:
        return {"action": "skipped", "reason": "Memory not loaded"}
    
    if current_count <= memory_threshold:
        return {
            "action": "no_action_needed",
            "current_count": current_count,
            "threshold": memory_threshold
        }
    
    # Perform consolidation
    cleanup = MemoryCleanup(memory_core)
    result = cleanup.consolidate_memories(max_memories=memory_threshold)
    
    return result

