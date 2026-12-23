#!/usr/bin/env python3
"""
Memory Cleanup and Optimization
================================
Automatic memory cleanup and consolidation to reduce memory usage
"""

import logging
import json
import threading
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, List, Optional
from pathlib import Path

logger = logging.getLogger(__name__)

def automatic_consolidation_allowed(memory_core) -> bool:
    """Do not infer authority to delete enhanced history from a resource threshold.

    Explicit cleanup APIs remain separate; callers must check the wrapper before
    unwrapping it for automatic cleanup, even when FAISS is unavailable.
    """
    return not (hasattr(memory_core, "json_memory") and hasattr(memory_core, "vector_memory"))


def _cleanup_failure(reason, error, count=None):
    """Keep existing report keys while distinguishing failed persistence."""
    return {
        "action": "error", "attempted": True, "action_taken": False,
        "no_op_reason": reason, "original_count": count, "final_count": count,
        "removed": 0, "persisted": False, "error": str(error),
        "metadata_before": 0, "metadata_after": 0,
        "faiss_before": 0, "faiss_after": 0,
        "rss_before_mb": 0.0, "rss_after_mb": 0.0,
        "vector_rebuild_status": "not_attempted", "vector_rebuild_success": False,
    }


def _is_recent(mem_date, cutoff_date):
    """Compare explicit offsets to the local cutoff on the UTC timeline."""
    if mem_date.utcoffset() is not None:
        return mem_date.astimezone(timezone.utc) >= cutoff_date.astimezone(timezone.utc)
    return mem_date >= cutoff_date


def _commit_selection(primary, selected):
    """Call under the existing primary save lock; restore live rows on failure."""
    previous = primary.memory_log
    primary.memory_log = selected
    try:
        if primary._save() is not True:
            raise RuntimeError("Primary cleanup save did not confirm persistence")
    except Exception:
        primary.memory_log = previous
        raise


class MemoryCleanup:
    """Memory cleanup and optimization utilities"""
    
    def __init__(self, memory_core):
        """
        Initialize MemoryCleanup.
        
        Args:
            memory_core: MemoryCore instance
        """
        self.memory_core = memory_core
    
    def _run_locked(self, operation, *args):
        primary = getattr(self.memory_core, "json_memory", self.memory_core)
        try:
            # MemoryCore takes its load lock before its save lock.
            if hasattr(primary, "load_if_needed"):
                primary.load_if_needed()
            lock = getattr(primary, "_save_file_lock", None)
            if not isinstance(lock, type(threading.RLock())):
                return _cleanup_failure("primary_lock_unavailable", "Cleanup requires a primary save lock")
            with lock:
                if getattr(primary, "persistence_blocked", False):
                    return _cleanup_failure("persistence_blocked", "Primary memory writes are fenced")
                return operation(*args)
        except Exception as exc:
            return _cleanup_failure("consolidation_error", exc)

    def consolidate_memories(self, max_memories: int = 4000, keep_recent_days: int = 30) -> Dict[str, Any]:
        return self._run_locked(self._consolidate_memories_locked, max_memories, keep_recent_days)

    def _consolidate_memories_locked(self, max_memories: int, keep_recent_days: int) -> Dict[str, Any]:
        """
        Authoritative cleanup for JSON + vector memory.
        Handles both MemoryCore and EnhancedMemoryCore without causing a second heavy spike.
        """
        # Normalize memory implementations: MemoryCore vs EnhancedMemoryCore
        mem = self.memory_core
        is_enhanced = hasattr(mem, "json_memory") and hasattr(mem, "vector_memory")
        json_mem = mem.json_memory if is_enhanced else mem
        vector_mem = mem.vector_memory if is_enhanced else None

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
        
        try:
            # Get cutoff date
            cutoff_date = datetime.now() - timedelta(days=keep_recent_days)
            
            # Separate memories into categories
            recent_memories = []
            high_priority_memories = []
            old_low_priority = []
            
            for memory in json_mem.memory_log:
                memory_time = memory.get("time", "")
                try:
                    if memory_time:
                        mem_date = datetime.fromisoformat(memory_time.replace('Z', '+00:00'))
                    else:
                        mem_date = datetime.now()
                except Exception:
                    mem_date = datetime.now()
                
                priority = memory.get("priority", 0.5)
                
                # Keep recent memories (last N days)
                if _is_recent(mem_date, cutoff_date):
                    recent_memories.append(memory)
                # Keep high priority memories (priority > 0.7)
                elif priority > 0.7:
                    high_priority_memories.append(memory)
                else:
                    old_low_priority.append(memory)
            
            # Combine memories to keep
            memories_to_keep = recent_memories + high_priority_memories
            
            # If still too many, sort by priority and keep top N
            if len(memories_to_keep) > max_memories:
                memories_to_keep.sort(key=lambda x: x.get("priority", 0.5), reverse=True)
                memories_to_keep = memories_to_keep[:max_memories]
            
            # Commit authoritative JSON before any derived vector work.
            removed_count = original_count - len(memories_to_keep)
            try:
                _commit_selection(json_mem, memories_to_keep)
            except Exception as exc:
                return _cleanup_failure("save_failed", exc, original_count)

            vector = self._reconcile_vector(vector_mem, memories_to_keep)

            # Force garbage collection to free memory
            try:
                import gc
                gc.collect()
            except Exception:
                pass

            # Capture RSS after cleanup
            rss_after_mb = rss_before_mb
            try:
                import psutil, os
                proc = psutil.Process(os.getpid())
                rss_after_mb = proc.memory_info().rss / (1024 * 1024)
            except Exception:
                pass
            
            logger.info(f"Memory consolidation: {original_count} -> {len(memories_to_keep)} (removed {removed_count})")
            
            return {
                "action": "consolidated",
                "attempted": True,
                "action_taken": True,
                "no_op_reason": None,
                "original_count": original_count,
                "final_count": len(memories_to_keep),
                "removed": removed_count,
                "rss_before_mb": rss_before_mb,
                "rss_after_mb": rss_after_mb,
                "persisted": True,
                **vector,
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
                "error": str(e),
            }
    
    def _reconcile_vector(self, vector_mem, memories_to_keep):
        """Reuse the existing optional vector reconciliation after primary commit."""
        # Vector reconciliation (EnhancedMemoryCore only)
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
                from .memory_vector import VECTOR_REBUILD_SAFE_MAX, _vector_rebuild_diagnostics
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
                        vector_rebuild_status, vector_error = _vector_rebuild_diagnostics(
                            vector_metrics, kept_count, VECTOR_REBUILD_SAFE_MAX, default_status="failed")
                        # The sanitized status, success flag and diagnostic must agree.
                        # Missing/rejected status or an error cannot certify a rebuild.
                        vector_rebuild_success = (
                            vector_rebuild_status in ("rebuilt", "not_applicable")
                            and vector_metrics.get("vector_rebuild_success") is True
                            and vector_error is None
                        )
                        if not vector_rebuild_success and vector_rebuild_status in ("rebuilt", "not_applicable"):
                            vector_rebuild_status = "failed"
                        if vector_rebuild_status == "failed" and vector_error is None:
                            vector_error = "Vector rebuild not confirmed"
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
            except Exception:
                # Vector reconciliation failed; mark degraded but keep JSON cleanup
                vector_error = "Vector cleanup reconciliation failed"
                vector_rebuild_status = "failed"
                vector_rebuild_success = False
                metadata_after = metadata_before
                faiss_after = faiss_before
                try:
                    setattr(vector_mem, "degraded", True)
                    setattr(vector_mem, "rebuild_pending", False)
                except Exception:
                    pass
                try:
                    if hasattr(vector_mem, "record_rebuild_outcome"):
                        vector_mem.record_rebuild_outcome("failed", "exception", vector_error)
                except Exception:
                    pass

        if vector_mem is not None and not vector_rebuild_success:
            try:
                vector_mem.degraded = True
                if vector_rebuild_status == "deferred":
                    vector_mem.rebuild_pending = True
            except Exception:
                pass
        return {
            "metadata_before": metadata_before, "metadata_after": metadata_after,
            "faiss_before": faiss_before, "faiss_after": faiss_after,
            "vector_rebuild_status": vector_rebuild_status,
            "vector_rebuild_success": vector_rebuild_success,
            "error": vector_error,
        }

    def cleanup_old_memories(self, days: int = 90, min_priority: float = 0.3) -> Dict[str, Any]:
        return self._run_locked(self._cleanup_old_memories_locked, days, min_priority)

    def _cleanup_old_memories_locked(self, days: int, min_priority: float) -> Dict[str, Any]:
        """
        Remove old low-priority memories.
        
        Args:
            days: Remove memories older than N days
            min_priority: Only remove memories with priority below this
            
        Returns:
            Dictionary with cleanup results
        """
        primary = getattr(self.memory_core, "json_memory", self.memory_core)
        vector_mem = getattr(self.memory_core, "vector_memory", None)
        if not hasattr(primary, "memory_log"):
            return _cleanup_failure("memory_core_no_memory_log", "Memory core does not have memory_log")

        original_count = len(primary.memory_log)
        cutoff_date = datetime.now() - timedelta(days=days)
        
        try:
            kept_memories = []
            removed_memories = []
            
            for memory in primary.memory_log:
                memory_time = memory.get("time", "")
                priority = memory.get("priority", 0.5)
                
                try:
                    if memory_time:
                        mem_date = datetime.fromisoformat(memory_time.replace('Z', '+00:00'))
                    else:
                        mem_date = datetime.now()
                except Exception:
                    mem_date = datetime.now()
                
                # Keep if recent OR high priority
                if _is_recent(mem_date, cutoff_date) or priority >= min_priority:
                    kept_memories.append(memory)
                else:
                    removed_memories.append(memory)
            
            try:
                _commit_selection(primary, kept_memories)
            except Exception as exc:
                return _cleanup_failure("save_failed", exc, original_count)

            # Age cleanup previously had no derived rebuild. Mark an attached
            # index stale without initiating a new embedding/rebuild operation.
            vector_status = "not_applicable"
            vector_success = True
            if vector_mem is not None and removed_memories:
                vector_status = "deferred"
                vector_success = False
                try:
                    vector_mem.degraded = True
                    vector_mem.rebuild_pending = True
                except Exception:
                    vector_status = "failed"
            elif vector_mem is not None:
                vector_status = "unchanged"
                vector_success = not getattr(vector_mem, "degraded", False)
            
            logger.info(f"Memory cleanup: {original_count} -> {len(kept_memories)} (removed {len(removed_memories)})")
            
            return {
                "action": "cleaned",
                "original_count": original_count,
                "final_count": len(kept_memories),
                "removed": len(removed_memories),
                "persisted": True,
                "action_taken": True,
                "vector_rebuild_status": vector_status,
                "vector_rebuild_success": vector_success,
            }

        except Exception as e:
            logger.error(f"Error cleaning up memories: {e}")
            return _cleanup_failure("consolidation_error", e, original_count)
    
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

