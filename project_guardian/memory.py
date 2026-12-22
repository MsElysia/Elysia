# project_guardian/memory.py
# Memory Core System for Project Guardian
# Enhanced with TimelineMemory integration for persistent event logging

import datetime
import json
import os
import logging
import threading
import hashlib
import math
from contextlib import contextmanager, ExitStack
from typing import List, Dict, Any, Optional

try:
    from .timeline_memory import TimelineMemory
    from .memory_vector_search import MemoryVectorSearch, add_vector_search_to_memory_core
except ImportError:
    try:
        from timeline_memory import TimelineMemory
        from memory_vector_search import MemoryVectorSearch, add_vector_search_to_memory_core
    except ImportError:
        TimelineMemory = None
        try:
            from memory_vector_search import MemoryVectorSearch, add_vector_search_to_memory_core
        except ImportError:
            MemoryVectorSearch = None
            add_vector_search_to_memory_core = None

logger = logging.getLogger(__name__)

class MemoryCore:
    """
    Persistent memory system for Project Guardian.
    Provides timestamped memory storage with JSON persistence.
    Enhanced with TimelineMemory integration for SQLite-backed event logging.
    """
    
    def __init__(
        self,
        filepath: str = "guardian_memory.json",
        timeline_memory: Optional[TimelineMemory] = None,
        enable_timeline_logging: bool = True,
        enable_vector_search: bool = False,
        max_memories: Optional[int] = None,
        lazy_load: bool = False,
    ):
        self.memory_log: List[Dict[str, Any]] = []
        self.filepath = filepath
        # Configurable max memories (None = no limit)
        self.max_memories = max_memories
        self._lazy_load = lazy_load
        self.loaded: bool = False
        self._load_lock = threading.Lock()
        self._save_file_lock = threading.RLock()
        # Exact primary bytes observed at successful load/save. None means absent.
        # Instance locks do not protect against another MemoryCore process.
        self._primary_digest: Optional[bytes] = None
        # A detached successful read can observe a primary created by another
        # adapter even when this writer was originally loaded against absence.
        self._observed_primary_present = False
        self._loaded_filepath: Optional[str] = None
        self._primary_lock_timeout_seconds = 5.0
        # A corrupt/unreadable authoritative JSON file must never be silently
        # overwritten by a later successful-looking memory write.
        self.persistence_blocked = False
        self.last_load_error: Optional[str] = None
        
        # Embeddings control (defer until startup completes)
        self._embeddings_enabled = False
        
        # TimelineMemory integration (optional)
        self.timeline = timeline_memory
        self.enable_timeline_logging = enable_timeline_logging and self.timeline is not None
        
        if lazy_load:
            logger.info("[Startup] MemoryCore JSON history load deferred (lazy_load=True)")
        else:
            self.load()
            self.loaded = True
        
        # Vector search (optional) - lazy initialization
        self.vector_search: Optional[MemoryVectorSearch] = None
        self._vector_search_enabled = enable_vector_search
        self._vector_index_built = False
        self._embed_on_startup = os.getenv("EMBED_ON_STARTUP", "false").lower() == "true"
        self._vector_embed_batch_counter = 0
        self._vector_embed_batch_every = max(1, int(os.getenv("MEMORY_VECTOR_EMBED_EVERY", "1") or 1))

        if enable_vector_search and MemoryVectorSearch:
            try:
                self.vector_search = MemoryVectorSearch()
                logger.info("MemoryCore: Vector search enabled (lazy indexing)")
                
                # Only index existing memories if EMBED_ON_STARTUP is true
                if self._embed_on_startup:
                    logger.info("MemoryCore: EMBED_ON_STARTUP=true, indexing existing memories...")
                    self._build_vector_index()
                else:
                    logger.debug("MemoryCore: EMBED_ON_STARTUP=false, skipping startup indexing (will index on-demand)")
            except Exception:
                logger.warning("Failed to initialize vector search; keyword search remains available")
                self.vector_search = None
    
    def load_if_needed(self) -> None:
        """
        Load full JSON history once (idempotent). Required before reads/writes
        that must see on-disk state when lazy_load was used at construction.
        """
        if self.loaded:
            return
        with self._load_lock:
            if self.loaded:
                return
            logger.info("[Startup] MemoryCore: loading JSON history (deferred)")
            self.load()
            self.loaded = True

    def is_loaded(self) -> bool:
        return self.loaded

    def get_memory_count(self, load_if_needed: bool = False) -> Optional[int]:
        """
        Return JSON memory entry count, or None if not loaded and load_if_needed is False.
        Pass load_if_needed=True for authoritative count (e.g. cleanup decisions).
        """
        if load_if_needed:
            self.load_if_needed()
        if not self.loaded or self.persistence_blocked:
            return None
        return len(self.memory_log)

    def get_memory_state(self, load_if_needed: bool = False) -> Dict[str, Any]:
        """
        Persistence-aware memory state for status APIs.
        When not loaded and load_if_needed=False, count is None (not "empty history").
        """
        if load_if_needed:
            self.load_if_needed()
        authoritative = self.loaded and not self.persistence_blocked
        return {
            "memory_loaded": authoritative,
            "json_loaded": authoritative,
            "memory_count": len(self.memory_log) if authoritative else None,
            "memory_count_authoritative": authoritative,
            "persistence_blocked": self.persistence_blocked,
            "last_load_error": self.last_load_error,
        }
    
    def _build_vector_index(self):
        """Build vector index from existing memories (lazy, called on first use or if EMBED_ON_STARTUP=true)."""
        if not self.vector_search or self._vector_index_built:
            return
        
        existing_memories = self.memory_log
        logger.info(f"MemoryCore: Building vector index for {len(existing_memories)} existing memories...")
        
        for i, memory in enumerate(existing_memories):
            memory_id = f"existing_{i}_{memory.get('time', '')}"
            text = memory.get('thought', '')
            if text:
                try:
                    self.vector_search.add_memory(memory_id, text, memory)
                except Exception:
                    logger.debug("Failed to index existing memory")
        
        self._vector_index_built = True
        logger.info("MemoryCore: Vector index built")
    
    def enable_embeddings(self):
        """
        Enable embeddings (call after startup completes).
        Idempotent: safe to call multiple times.
        """
        if self._embeddings_enabled:
            logger.debug("MemoryCore: Embeddings already enabled, skipping")
            return
        
        self._embeddings_enabled = True
        logger.info("MemoryCore: Embeddings enabled (startup complete)")
        
    def remember(
        self,
        thought: str,
        category: str = "general",
        priority: float = 0.5,
        metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        """
        Store a new memory entry with timestamp and metadata.
        Enhanced with TimelineMemory integration for persistent event logging.
        
        Args:
            thought: The memory content
            category: Memory category (e.g., 'safety', 'task', 'mutation', 'conversation')
            priority: Priority level (0.0 to 1.0)
            metadata: Optional additional metadata
        """
        self._remember_with_outcome(thought, category, priority, metadata)

    def _remember_with_outcome(self, thought, category, priority, metadata) -> bool:
        """Return True only for this call's committed primary write; False for suppression."""
        self.load_if_needed()
        with self._save_file_lock:
            return self._remember_committed(thought, category, priority, metadata)

    def _remember_committed(self, thought, category, priority, metadata) -> bool:
        """Preserve the existing boolean outcome contract."""
        return self._remember_record_committed(thought, category, priority, metadata) is not None

    def _remember_with_receipt(self, thought, category, priority, metadata) -> Optional[Dict[str, Any]]:
        """Return a detached record for this exact successful primary write."""
        self.load_if_needed()
        with self._save_file_lock:
            return self._remember_record_committed(thought, category, priority, metadata)

    def _remember_record_committed(self, thought, category, priority, metadata) -> Optional[Dict[str, Any]]:
        """Serialize eviction, primary save and secondary publication per instance."""
        try:
            from .startup_runtime_guard import should_skip_nonessential_remember

            if should_skip_nonessential_remember(category, float(priority or 0), thought or ""):
                logger.debug("MemoryCore.remember skipped (startup memory-thin mode)")
                return None
        except Exception:
            pass
        try:
            from .memory_noise import routine_autonomy_remember_suppressed

            if routine_autonomy_remember_suppressed(category, float(priority or 0), thought):
                logger.debug("MemoryCore.remember skipped (host RAM pressure + routine duplicate)")
                return None
        except Exception:
            pass
        try:
            from .memory_noise import is_low_value_memory_text

            if is_low_value_memory_text(thought, min_chars_for_substantive=22) and float(priority or 0) < 0.52:
                logger.debug("Memory remember skipped (noise text, low priority)")
                return None
        except Exception:
            pass
        # Reject low-value writes under memory pressure to reduce junk growth
        try:
            from pathlib import Path
            import json as _json
            cfg_path = Path(__file__).parent.parent / "config" / "memory_pressure.json"
            if cfg_path.exists():
                with open(cfg_path, "r") as f:
                    pressure_cfg = _json.load(f)
                count_thresh = pressure_cfg.get("low_value_write_reject_when_count_above", 1600)
                priority_thresh = pressure_cfg.get("low_value_write_reject_priority_below", 0.25)
                if len(self.memory_log) >= count_thresh and priority < priority_thresh:
                    return None
        except Exception:
            pass
        # Snapshot caller-owned metadata and prepare the receipt before any
        # primary mutation. A failed serialization cannot evict an old record.
        timestamp = datetime.datetime.now().isoformat()
        entry = {
            "time": timestamp,
            "thought": thought,
            "category": category,
            "priority": priority,
            "metadata": metadata or {}
        }
        # Match the durable JSON representation (including nested containers).
        # Retain the existing RuntimeError contract for unserializable records.
        try:
            entry = json.loads(json.dumps(entry))
            receipt = json.loads(json.dumps(entry))
        except (TypeError, ValueError, OverflowError):
            raise RuntimeError("MemoryCore remember record not serializable") from None
        # Preserve the complete prior state, including any entry evicted to
        # enforce capacity, until the primary JSON commit actually succeeds.
        previous_log = list(self.memory_log)
        # Enforce max_memories limit if set
        if self.max_memories is not None and len(self.memory_log) >= self.max_memories:
            self.memory_log.pop(0)

        self.memory_log.append(entry)
        try:
            if self._save() is not True:
                raise RuntimeError("MemoryCore remember save not confirmed")
        except Exception:
            # A failed write must not evict the oldest item or leave a phantom
            # new entry visible to retrieval and duplicate suppression.
            self.memory_log[:] = previous_log
            raise
        
        # Add to vector search index (only if embeddings are enabled)
        if self.vector_search and self._embeddings_enabled:
            try:
                from .memory_noise import is_embedding_entirely_skipped, is_low_value_memory_text

                if is_embedding_entirely_skipped(thought):
                    logger.debug("Skipping vector index for non-vectorizable fragment")
                elif is_low_value_memory_text(thought, min_chars_for_substantive=22):
                    logger.debug("Skipping vector index for low-value memory text")
                else:
                    self._vector_embed_batch_counter += 1
                    if self._vector_embed_batch_counter % self._vector_embed_batch_every != 0:
                        pass
                    else:
                        try:
                            if not self._vector_index_built:
                                self._build_vector_index()

                            memory_id = f"{category}_{timestamp}"
                            self.vector_search.add_memory(memory_id, thought, entry)
                        except Exception:
                            logger.debug("Vector search indexing failed")
            except Exception:
                logger.debug("Vector embed gate failed")
        
        # Log to TimelineMemory for persistent event logging
        if self.enable_timeline_logging and self.timeline:
            try:
                # Create event payload
                payload = {
                    "thought": thought,
                    "category": category,
                    "priority": priority,
                    "metadata": metadata or {}
                }
                
                # Guardian's loop timeline accepts TimelineEvent objects; the
                # alternate timeline retains its existing keyword interface.
                if __package__:
                    from .elysia_loop_core import TimelineMemory as LoopTimeline, TimelineEvent
                else:
                    from elysia_loop_core import TimelineMemory as LoopTimeline, TimelineEvent
                if type(self.timeline) is LoopTimeline:
                    self.timeline.log_event(TimelineEvent(
                        event_type=f"memory_{category}",
                        summary=f"Memory: {thought[:100]}",
                        payload=payload,
                    ))
                else:
                    self.timeline.log_event(
                        event_type=f"memory_{category}",
                        summary=f"Memory: {thought[:100]}",
                        payload=json.dumps(payload),
                        module="MemoryCore"
                    )
            except Exception:
                logger.debug("TimelineMemory logging failed")
        
        logger.debug("[Guardian Memory] %s: entry saved", timestamp)
        # Avoid flooding console with heartbeat pulses and startup lines
        if "[Heartbeat]" not in thought:
            print(f"[Guardian Memory] {timestamp}: entry saved")
        return receipt
        
    def recall_last(
        self,
        count: int = 1,
        category: Optional[str] = None,
        use_timeline: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Retrieve the most recent memories.
        Current JSON memory is authoritative by default; optional timeline results
        represent historical events, not restored current facts.
        
        Args:
            count: Number of memories to retrieve
            category: Filter by category (optional)
            use_timeline: If True, query TimelineMemory for additional events
            
        Returns:
            List of memory entries
        """
        self.load_if_needed()
        memories = self.memory_log
        if category:
            memories = [m for m in memories if m.get("category") == category]
        
        result = memories[-count:] if memories else []
        
        # Supplement with TimelineMemory events if enabled
        if use_timeline and self.enable_timeline_logging and self.timeline:
            try:
                # Query timeline for memory events
                event_type = f"memory_{category}" if category else None
                timeline_events = self.timeline.query_events(
                    event_type=event_type,
                    limit=count,
                    order_by="timestamp DESC"
                )
                
                # Convert timeline events to memory format
                timeline_memories = []
                for event in timeline_events:
                    try:
                        payload = json.loads(event.get("payload", "{}"))
                        timeline_memories.append({
                            "time": event.get("timestamp", ""),
                            "thought": payload.get("thought", event.get("summary", "")),
                            "category": payload.get("category", category or "general"),
                            "priority": payload.get("priority", 0.5),
                            "metadata": payload.get("metadata", {}),
                            "source": "timeline"
                        })
                    except Exception:
                        logger.debug("Failed to parse timeline event")
                
                # Merge and deduplicate
                all_memories = result + timeline_memories
                # Sort by timestamp
                all_memories.sort(key=lambda x: x.get("time", ""))
                result = all_memories[-count:]
            except Exception:
                logger.debug("TimelineMemory query failed")
        
        return result
        
    def search_memories(
        self,
        keyword: str,
        limit: int = 10,
        use_timeline: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Search memories by keyword.
        Current JSON memory is authoritative by default; optional timeline results
        represent historical events, not restored current facts.
        
        Args:
            keyword: Search term
            limit: Maximum number of results
            use_timeline: If True, search TimelineMemory as well
            
        Returns:
            List of matching memory entries
        """
        self.load_if_needed()
        results = []
        
        # Search local memory log
        for memory in reversed(self.memory_log):
            if keyword.lower() in memory["thought"].lower():
                results.append(memory)
                if len(results) >= limit:
                    break
        
        # Search TimelineMemory if enabled
        if use_timeline and self.enable_timeline_logging and self.timeline:
            try:
                # Query timeline events
                timeline_events = self.timeline.query_events(
                    summary_contains=keyword,
                    limit=limit,
                    order_by="timestamp DESC"
                )
                
                # Convert to memory format
                for event in timeline_events:
                    try:
                        payload = json.loads(event.get("payload", "{}"))
                        memory_entry = {
                            "time": event.get("timestamp", ""),
                            "thought": payload.get("thought", event.get("summary", "")),
                            "category": payload.get("category", "general"),
                            "priority": payload.get("priority", 0.5),
                            "metadata": payload.get("metadata", {}),
                            "source": "timeline"
                        }
                        
                        # Add if not already in results
                        if memory_entry not in results:
                            results.append(memory_entry)
                            if len(results) >= limit:
                                break
                    except Exception:
                        logger.debug("Failed to parse timeline event")
            except Exception:
                logger.debug("TimelineMemory search failed")
        
        return results[:limit]
    
    def search_semantic(
        self,
        query: str,
        limit: int = 10,
        threshold: float = 0.3
    ) -> List[Dict[str, Any]]:
        """
        Semantic similarity search using vector embeddings.
        
        Args:
            query: Search query
            limit: Maximum results
            threshold: Minimum similarity score (0.0-1.0)
            
        Returns:
            List of memory entries with similarity scores
        """
        self.load_if_needed()
        # Lazy indexing: build index on first use if not already built
        if self.vector_search and not self._vector_index_built:
            self._build_vector_index()
        
        if not self.vector_search:
            return self.search_memories(query, limit=limit)
        
        try:
            if self.vector_search.get_statistics().get("embedding_degraded") is True:
                logger.warning("Semantic provider unavailable, falling back to keyword search")
                return self.search_memories(query, limit=limit)
            # Search using vector similarity
            similar_memories = self.vector_search.search_similar(
                query,
                limit=limit,
                threshold=threshold
            )
            
            # Convert to memory format
            results = []
            for memory_id, similarity, metadata in similar_memories:
                # Try to find original memory
                # Extract time from memory_id if possible
                for memory in self.memory_log:
                    memory_text = memory.get("thought", "")
                    if memory_text and memory_id.endswith(memory.get("time", "")):
                        result_memory = memory.copy()
                        result_memory["similarity_score"] = similarity
                        result_memory["search_method"] = "semantic"
                        results.append(result_memory)
                        break
                else:
                    # Create from metadata if memory not found
                    if metadata:
                        results.append({
                            "similarity_score": similarity,
                            "search_method": "semantic",
                            "metadata": metadata
                        })
            
            return results
        except Exception:
            logger.error("Semantic search failed; falling back to keyword search")
            return self.search_memories(query, limit=limit)
    
    def get_memories_by_category(self, category: str) -> List[Dict[str, Any]]:
        """
        Get all memories in a specific category.
        
        Args:
            category: Memory category
            
        Returns:
            List of memories in the category
        """
        self.load_if_needed()
        return [m for m in self.memory_log if m.get("category") == category]

    def get_recent_memories(
        self,
        limit: int = 50,
        category: Optional[str] = None,
        load_if_needed: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Get most recent memories. Safe for UI/routes.
        Set load_if_needed=True to force load (memory-detail routes); False for non-forcing status.
        """
        if not load_if_needed and not self.loaded:
            return []
        return self.recall_last(limit, category)
        
    def dump_all(self) -> List[Dict[str, Any]]:
        """
        Get all memories. ADMIN/EXPORT only; use get_recent_memories for bounded UI/runtime.
        """
        self.load_if_needed()
        return self.memory_log.copy()
        
    def forget(self) -> None:
        """Clear the primary store only when preservation state is healthy."""
        self.load_if_needed()
        with self._save_file_lock:
            if self.persistence_blocked:
                raise RuntimeError("MemoryCore persistence blocked: explicit reload required")
            with self._primary_process_lock():
                if self.persistence_blocked:
                    raise RuntimeError("MemoryCore persistence blocked: cannot delete unreadable history")
                self._assert_primary_unchanged()
                # Only clear an existing primary covered by this writer's
                # unchanged generation. Never infer a clear from a missing
                # previously observed file, or publish empty state if removal
                # failed (including a removal that did not remove the file).
                if self._primary_digest is not None:
                    os.remove(self.filepath)
                if os.path.lexists(self.filepath) or self._current_primary_digest() is not None:
                    raise RuntimeError("MemoryCore clear did not remove the primary")
                self.memory_log = []
                self._primary_digest = None
                self._observed_primary_present = False
        print("[Guardian Memory] All memories cleared.")
        

    def _admit_primary_paths(self):
        """Preflight the lexical primary and cooperating lock before disk access.

        Do not resolve the path first: that would hide an existing redirected
        ancestor. Reuse the contained runtime guard for reparse points, file
        types and hard links. This is not a hostile concurrent filesystem fence.
        """
        if __package__:
            from .contained_startup import admit_runtime_storage_path
        else:
            from contained_startup import admit_runtime_storage_path

        primary = admit_runtime_storage_path(self.filepath, directory=False)
        if os.path.normcase(str(primary)) != os.path.normcase(os.path.abspath(self.filepath)):
            raise RuntimeError("MemoryCore primary path must resolve lexically")
        lock = admit_runtime_storage_path(
            str(primary) + ".memorycore.lock", directory=False
        )
        return primary, lock

    @contextmanager
    def _primary_process_lock(self):
        """Bounded OS sidecar lock for all cooperating Elysia MemoryCore writers.

        The stable sidecar must never be deleted (even after success); primary
        replaces must always occur while the lock is held. External writers
        that ignore this protocol and power-loss durability are not covered.
        """
        import errno
        import stat
        import time

        fd = None
        acquired = False
        windows = os.name == "nt"
        try:
            _primary, lock = self._admit_primary_paths()
            lock_path = os.path.normcase(str(lock))
            os.makedirs(os.path.dirname(lock_path), exist_ok=True)
            self._admit_primary_paths()
            flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(lock_path, flags | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
                os.write(fd, bytes((0,)))
                os.fsync(fd)
            except FileExistsError:
                fd = os.open(lock_path, flags | nofollow)

            def check_sidecar_identity():
                opened = os.fstat(fd)
                named = os.lstat(lock_path)
                if (not stat.S_ISREG(opened.st_mode)
                        or stat.S_ISLNK(named.st_mode)
                        or opened.st_nlink != 1
                        or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)):
                    raise RuntimeError("MemoryCore sidecar lock identity is unsafe")

            check_sidecar_identity()
            deadline = time.monotonic() + self._primary_lock_timeout_seconds
            if windows:
                import msvcrt
            else:
                import fcntl
            while True:
                try:
                    if windows:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError("MemoryCore process lock timed out") from None
                    time.sleep(0.025)
            check_sidecar_identity()
            self._admit_primary_paths()
        except Exception:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    # Close may already have released the descriptor; never retry.
                    logger.warning("MemoryCore process lock close failed")
            self.persistence_blocked = True
            self.last_load_error = (
                "MemoryCore primary lock unavailable; explicit reload required"
            )[:200]
            raise RuntimeError(self.last_load_error) from None
        try:
            yield
        finally:
            unlock_failed = False
            try:
                if acquired:
                    if windows:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                unlock_failed = True
                logger.warning("MemoryCore process lock release failed")
            finally:
                try:
                    os.close(fd)
                except OSError:
                    # A reported close error does not prove the descriptor is
                    # still open. Never retry or mask a consumer exception or
                    # a confirmed primary commit with a cleanup failure.
                    logger.warning("MemoryCore process lock close failed")
                    if unlock_failed:
                        # Neither release operation was confirmed. Preserve
                        # the committed receipt, but fence future operations.
                        self.persistence_blocked = True
                        self.last_load_error = (
                            "MemoryCore process lock release unconfirmed; explicit reload required"
                        )

    def _current_primary_digest(self) -> Optional[bytes]:
        """Hash exact primary bytes, distinguishing missing from unreadable."""
        primary, _lock = self._admit_primary_paths()
        try:
            digest = hashlib.sha256()
            with open(primary, "rb") as source:
                for block in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(block)
            return digest.digest()
        except FileNotFoundError:
            return None

    def _read_decoded_primary(self, *, strict_json=False):
        """Decode the exact bytes whose digest identifies the observation.

        Caller holds the existing instance/save and OS sidecar locks.
        """
        primary, _lock = self._admit_primary_paths()
        with open(primary, "rb") as source:
            raw = source.read()
        if strict_json:
            def unique_object(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate primary JSON field")
                    result[key] = value
                return result

            def finite_float(value):
                number = float(value)
                if not math.isfinite(number):
                    raise ValueError("nonfinite primary JSON number")
                return number

            decoded = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                                 parse_float=finite_float, parse_constant=finite_float)
        else:
            decoded = json.loads(raw.decode("utf-8"))
        if not isinstance(decoded, list) or any(not isinstance(x, dict) for x in decoded):
            raise ValueError("memory history must be a JSON list of records")
        return decoded, hashlib.sha256(raw).digest()

    @contextmanager
    def verified_primary_guard(self, *, strict_json=False):
        """Hold the existing primary coordination while consuming a snapshot.

        Read-only, never refreshes a writer receipt. A short cooperating
        consumer commit may execute under this guard; never hold it over
        inference, network calls or a nested primary read/write.
        """
        self.load_if_needed()
        with self._save_file_lock, ExitStack() as stack:
            if (self.persistence_blocked
                    or self._loaded_filepath != os.path.abspath(self.filepath)):
                raise RuntimeError("MemoryCore primary unavailable; explicit reload required")
            try:
                stack.enter_context(self._primary_process_lock())
                try:
                    records, digest = (self._read_decoded_primary(strict_json=True)
                                       if strict_json else self._read_decoded_primary())
                except FileNotFoundError:
                    if (self._primary_digest is not None or self._observed_primary_present
                            or self.memory_log):
                        raise RuntimeError("Previously observed primary missing")
                    records, digest = [], None
                else:
                    self._observed_primary_present = True
            except Exception:
                # Preserve the loaded write receipt. The existing digest fence applies.
                raise RuntimeError("MemoryCore primary unavailable for verified read") from None
            # Consumer exceptions propagate unchanged, but all locks are released.
            yield records, digest

    def verified_primary_snapshot(self):
        """Detached authoritative observation, not a reload or writer grant."""
        with self.verified_primary_guard() as observation:
            return observation

    def _assert_primary_unchanged(self) -> None:
        """Fence a loaded writer if another process changed its primary store.

        This detects sequential/interleaved changes; it is NOT an OS-level
        cross-process transaction lock for simultaneous replace operations.
        """
        if self._loaded_filepath != os.path.abspath(self.filepath):
            reason = "MemoryCore primary path changed since load; explicit reload required"
        else:
            try:
                current_digest = self._current_primary_digest()
            except Exception:
                reason = (
                    "MemoryCore primary read failed; "
                    "explicit reload required"
                )
            else:
                reason = (
                    "MemoryCore primary changed since load; stale writer blocked "
                    "until explicit reload"
                    if (current_digest != self._primary_digest
                        or (current_digest is None and self._observed_primary_present))
                    else None
                )
        if reason:
            self.persistence_blocked = True
            self.last_load_error = reason[:200]
            raise RuntimeError(reason)

    def restore_records(self, records: List[Dict[str, Any]]) -> bool:
        """Explicitly replace healthy JSON history, without replay or secondary writes."""
        if type(self) is not MemoryCore:
            raise RuntimeError("snapshot restore requires a JSON-only MemoryCore")
        if not isinstance(records, list):
            raise ValueError("snapshot memories must be a list")
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("thought"), str):
                raise ValueError("snapshot record requires a string thought")
            for field in ("time", "timestamp", "category"):
                if field in record and not isinstance(record[field], str):
                    raise ValueError(f"invalid snapshot record {field}")
            if "metadata" in record and not isinstance(record["metadata"], dict):
                raise ValueError("invalid snapshot record metadata")
            if "priority" in record and type(record["priority"]) not in (int, float):
                raise ValueError("invalid snapshot record priority")
        # Validate JSON compatibility and detach nested values before touching state.
        replacement = json.loads(json.dumps(records, allow_nan=False))
        self.load_if_needed()
        with self._save_file_lock:
            if self.vector_search is not None or self._vector_search_enabled:
                raise RuntimeError("snapshot restore requires detached vector stores")
            # Both supported SQLite timelines hold historical event/task evidence,
            # not a replica of current JSON memory. Leave it entirely untouched.
            if self.timeline is not None:
                if __package__:
                    from .timeline_memory import TimelineMemory as HistoricalTimeline
                    from .elysia_loop_core import TimelineMemory as LoopTimeline
                else:
                    from timeline_memory import TimelineMemory as HistoricalTimeline
                    from elysia_loop_core import TimelineMemory as LoopTimeline
                if type(self.timeline) not in (HistoricalTimeline, LoopTimeline):
                    raise RuntimeError("snapshot restore requires a supported historical timeline")
            elif self.enable_timeline_logging:
                raise RuntimeError("snapshot restore requires a consistent timeline attachment")
            if self.max_memories is not None and len(replacement) > self.max_memories:
                raise ValueError("snapshot exceeds configured memory capacity")
            if self._save(replacement_log=replacement) is not True:
                raise RuntimeError("snapshot restore save not confirmed")
            if self.memory_log is not replacement:
                self.persistence_blocked = True
                self.last_load_error = "MemoryCore snapshot publication unconfirmed; explicit reload required"
                raise RuntimeError(self.last_load_error)
            return True

    def _save(self, *, replacement_log: Optional[List[Dict[str, Any]]] = None) -> bool:
        """
        Atomically save memories to JSON file.

        Writes to a temp file, fsyncs, then os.replace. Returns True only when
        the durable replace succeeds. Raises RuntimeError after retries so
        callers (e.g. pilot inbox) cannot treat a failed write as success.
        """
        import time as _time
        import tempfile

        self.load_if_needed()
        with self._save_file_lock:
            if self.persistence_blocked:
                raise RuntimeError("MemoryCore persistence blocked: explicit reload required")
            with self._primary_process_lock():
                if self.persistence_blocked:
                    raise RuntimeError("MemoryCore persistence blocked: repair/reload original history first")
                self._assert_primary_unchanged()
                directory = os.path.dirname(os.path.abspath(self.filepath)) or "."
                try:
                    os.makedirs(directory, exist_ok=True)
                except Exception:
                    # Setup precedes the existing three staged-write attempts.
                    # No primary mutation has occurred; preserve refusal/rollback.
                    raise RuntimeError("MemoryCore durable save failed: directory setup") from None
                for attempt in range(3):
                    tmp_path = None
                    try:
                        fd, tmp_path = tempfile.mkstemp(
                            prefix=".guardian_memory_",
                            suffix=".tmp",
                            dir=directory,
                        )
                        with os.fdopen(fd, "w", encoding="utf-8") as f:
                            json.dump(self.memory_log if replacement_log is None else replacement_log, f, indent=2)
                            f.flush()
                            os.fsync(f.fileno())
                        # Bind the next observed generation to the exact staged bytes.
                        with open(tmp_path, "rb") as staged:
                            staged_digest = hashlib.sha256(staged.read()).digest()
                        # Recheck immediately before replace; another loaded writer
                        # may have committed while our temp file was being written.
                        self._assert_primary_unchanged()
                        os.replace(tmp_path, self.filepath)
                        tmp_path = None
                        if replacement_log is not None:
                            # Confirm the exact published generation under the same
                            # process lock before exposing replacement records.
                            try:
                                if self._current_primary_digest() != staged_digest:
                                    raise RuntimeError("snapshot primary readback mismatch")
                            except Exception:
                                self.persistence_blocked = True
                                self.last_load_error = "MemoryCore snapshot commit unconfirmed; explicit reload required"
                                raise RuntimeError(self.last_load_error) from None
                            self.memory_log = replacement_log
                        self._primary_digest = staged_digest
                        try:
                            from memory_storage_config import notify_usb_persist_mirror
                            notify_usb_persist_mirror(self.filepath)
                        except ImportError:
                            pass
                        except Exception:
                            # Primary bytes have already committed; the optional
                            # mirror must not convert that success into a false fail.
                            logger.warning("MemoryCore optional mirror failed")
                        return True
                    except Exception:
                        if tmp_path:
                            try:
                                os.unlink(tmp_path)
                            except OSError:
                                pass
                        # Stale/unreadable history is not a transient disk failure.
                        if self.persistence_blocked:
                            raise RuntimeError(
                                "MemoryCore persistence blocked: explicit reload required"
                            ) from None
                        _time.sleep(0.04 * (attempt + 1))
                print("[Guardian Memory] Save failed after retries")
                raise RuntimeError("MemoryCore durable save failed") from None

    def load(self) -> None:
        """Reload authoritative JSON and preserve unreadable originals in place.

        A broken file is not an empty store. Keep its bytes untouched and fence
        further primary writes until an explicit successful reload after repair.
        This avoids destructive automatic quarantine/migration in an installed app.
        """
        with self._save_file_lock:
            try:
                with self._primary_process_lock():
                    if not os.path.exists(self.filepath):
                        if (self.persistence_blocked or self._primary_digest is not None
                                or self._observed_primary_present):
                            self.persistence_blocked = True
                            self.last_load_error = (
                                "Previously loaded primary missing; restore original before explicit reload"
                            )
                            return
                        self.memory_log = []
                        self._primary_digest = None
                        self._loaded_filepath = os.path.abspath(self.filepath)
                        self.last_load_error = None
                        return
                    try:
                        # Decode the same bytes used for our generation receipt.
                        decoded, digest = self._read_decoded_primary()
                        self.memory_log = decoded
                        self._primary_digest = digest
                        self._observed_primary_present = True
                        self._loaded_filepath = os.path.abspath(self.filepath)
                        self.persistence_blocked = False
                        self.last_load_error = None
                        print(f"[Guardian Memory] Loaded {len(self.memory_log)} past memories.")
                    except Exception:
                        self.memory_log = []
                        self.persistence_blocked = True
                        self.last_load_error = "MemoryCore authoritative history unreadable; explicit reload required"
                        logger.error("MemoryCore authoritative history unreadable; writes blocked; explicit reload required")

            except Exception:
                # Failed lock acquisition is not an empty authoritative store.
                self.memory_log = []
                self.persistence_blocked = True
                self.last_load_error = "MemoryCore authoritative load failed closed; explicit reload required"
                logger.error("MemoryCore authoritative load failed closed; explicit reload required")

    def consolidate(self, max_memories: int = 5000, keep_recent_days: int = 30) -> Dict[str, Any]:
        """
        Consolidate memories to reduce memory usage.
        
        Args:
            max_memories: Maximum number of memories to keep
            keep_recent_days: Keep all memories from last N days
            
        Returns:
            Dictionary with consolidation results
        """
        self.load_if_needed()
        from .memory_cleanup import MemoryCleanup
        cleanup = MemoryCleanup(self)
        return cleanup.consolidate_memories(max_memories=max_memories, keep_recent_days=keep_recent_days)
    
    def cleanup_old_memories(self, days: int = 90, min_priority: float = 0.3) -> Dict[str, Any]:
        """
        Remove old low-priority memories.
        
        Args:
            days: Remove memories older than N days
            min_priority: Only remove memories with priority below this
            
        Returns:
            Dictionary with cleanup results
        """
        self.load_if_needed()
        from .memory_cleanup import MemoryCleanup
        cleanup = MemoryCleanup(self)
        return cleanup.cleanup_old_memories(days=days, min_priority=min_priority)
    
    def get_memory_stats(self) -> Dict[str, Any]:
        """
        Get memory system statistics.
        Enhanced with TimelineMemory statistics if available.
        
        Returns:
            Dictionary with memory statistics
        """
        if not self.loaded or self.persistence_blocked:
            return {
                "total_memories": None,
                "categories": {},
                "oldest_memory": None,
                "newest_memory": None,
                "timeline_integration": self.enable_timeline_logging,
                "json_loaded": False,
                "memory_loaded": False,
                "memory_count_authoritative": False,
            }
        categories = {}
        for memory in self.memory_log:
            cat = memory.get("category", "unknown")
            categories[cat] = categories.get(cat, 0) + 1
        
        stats = {
            "total_memories": len(self.memory_log),
            "categories": categories,
            "oldest_memory": self.memory_log[0]["time"] if self.memory_log else None,
            "newest_memory": self.memory_log[-1]["time"] if self.memory_log else None,
            "timeline_integration": self.enable_timeline_logging,
            "json_loaded": True,
            "memory_loaded": True,
            "memory_count_authoritative": True,
        }
        
        # Add TimelineMemory stats if enabled
        if self.enable_timeline_logging and self.timeline:
            try:
                timeline_stats = self.timeline.get_statistics()
                stats["timeline_stats"] = {
                "total_events": timeline_stats.get("total_events", 0),
                "total_tasks": timeline_stats.get("total_tasks", 0)
                }
            except Exception:
                logger.debug("Failed to get TimelineMemory stats")
        
        return stats
    
    def get_timeline_memories(
        self,
        event_type: Optional[str] = None,
        start_time: Optional[datetime.datetime] = None,
        end_time: Optional[datetime.datetime] = None,
        limit: int = 50
    ) -> List[Dict[str, Any]]:
        """
        Query historical events from TimelineMemory, not current JSON facts.
        
        Args:
            event_type: Filter by event type (e.g., 'memory_conversation')
            start_time: Start time for query
            end_time: End time for query
            limit: Maximum number of results
            
        Returns:
            List of memory entries from timeline
        """
        if not self.enable_timeline_logging or not self.timeline:
            return []
        
        try:
            # Build query parameters
            events = self.timeline.query_events(
                event_type=event_type,
                start_time=start_time.isoformat() if start_time else None,
                end_time=end_time.isoformat() if end_time else None,
                limit=limit,
                order_by="timestamp DESC"
            )
            
            # Convert to memory format
            memories = []
            for event in events:
                try:
                    payload = json.loads(event.get("payload", "{}"))
                    memories.append({
                        "time": event.get("timestamp", ""),
                        "thought": payload.get("thought", event.get("summary", "")),
                        "category": payload.get("category", "general"),
                        "priority": payload.get("priority", 0.5),
                        "metadata": payload.get("metadata", {}),
                        "source": "timeline",
                        "event_type": event.get("event_type", "")
                    })
                except Exception:
                    logger.debug("Failed to parse timeline event")
            
            return memories
        except Exception:
            logger.error("Error querying TimelineMemory")
            return [] 