# project_guardian/memory_snapshot.py
# Memory Snapshot and Backup System
# Provides daily snapshots and backup shards for memory recovery

import os
import json
import math
import tempfile
import shutil
import logging
from typing import Dict, Any, List, Optional
from datetime import datetime, timedelta
from pathlib import Path

if __package__:
    from .contained_startup import ContainedStartupError, admit_runtime_storage_path
else:
    from contained_startup import ContainedStartupError, admit_runtime_storage_path

logger = logging.getLogger(__name__)


class MemorySnapshot:
    """
    Manages memory snapshots and backups.
    Provides daily snapshots + 3 backup shards for recovery.
    """
    
    def __init__(
        self,
        snapshot_dir: str = "memory/snapshots",
        backup_shards: int = 3,
        retention_days: int = 30
    ):
        self.snapshot_dir = admit_runtime_storage_path(snapshot_dir, directory=True)
        self.backup_shards = backup_shards
        self.retention_days = retention_days
        self.shard_dirs = [
            self.snapshot_dir / f"shard_{i+1}" for i in range(backup_shards)
        ]

        # Admit the entire configured layout before creating any directory.
        self._admit_directories()
        for directory in (self.snapshot_dir, *self.shard_dirs):
            admit_runtime_storage_path(directory, directory=True).mkdir(
                parents=True, exist_ok=True
            )

    def _admit_directories(self) -> None:
        """Reject stable redirects before any paired publication or retention."""
        for directory in (self.snapshot_dir, *self.shard_dirs):
            admit_runtime_storage_path(directory, directory=True)

    @staticmethod
    def _admitted_files(directory: Path, pattern: str) -> List[Path]:
        """Do not inspect contents or remove entries with inadmissible paths."""
        try:
            directory = admit_runtime_storage_path(directory, directory=True)
            files = []
            for path in directory.glob(pattern):
                try:
                    files.append(admit_runtime_storage_path(path, directory=False))
                except ContainedStartupError:
                    continue
            return files
        except (ContainedStartupError, OSError):
            return []

    @staticmethod
    def _read_snapshot(path: Path) -> Dict[str, Any]:
        """Admit the exact serialized JSON before reading or publishing it."""
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    # Do not put raw field names or values in diagnostics.
                    raise ValueError("duplicate snapshot JSON field")
                result[key] = value
            return result

        def finite_float(value):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("nonfinite snapshot JSON number")
            return number

        path = admit_runtime_storage_path(path, directory=False)
        with open(path, "r", encoding="utf-8") as source:
            data = json.load(source, object_pairs_hook=unique_object,
                             parse_float=finite_float, parse_constant=finite_float)
        if not isinstance(data, dict) or not isinstance(data.get("memories"), list):
            raise ValueError("Snapshot must contain a memories list")
        if "memory_count" in data:
            count = data["memory_count"]
            if type(count) is not int or count < 0 or count != len(data["memories"]):
                raise ValueError("Snapshot memory_count must match the memories list")
        return data

    def create_snapshot(
        self,
        memory_data: List[Dict[str, Any]],
        vector_index_path: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None
    ) -> str:
        """
        Create a snapshot of current memory state.
        
        Args:
            memory_data: Memory entries to snapshot
            vector_index_path: Optional path to vector index
            metadata: Optional snapshot metadata
            
        Returns:
            Snapshot file path
        """
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        
        snapshot_data = {
            "timestamp": datetime.now().isoformat(),
            "memory_count": len(memory_data),
            "memories": memory_data,
            "metadata": metadata or {},
            "vector_index_path": vector_index_path
        }
        
        staged = []
        try:
            self._admit_directories()
            # Stage independent copies outside the recovery glob before publishing.
            shard_idx = len(list(self.shard_dirs[0].glob("*.json"))) % self.backup_shards
            shard_dir = self.shard_dirs[shard_idx]
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=admit_runtime_storage_path(self.snapshot_dir, directory=True), suffix=".tmp",
                                             delete=False) as f:
                staged.append(Path(f.name))
                json.dump(snapshot_data, f, indent=2, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            # Check the actual closed staged artifact, not just the Python
            # mapping: JSON key coercion can create duplicate names.
            self._read_snapshot(staged[0])
            # Copy the serialized bytes, not the potentially mutable input.
            with tempfile.NamedTemporaryFile(mode="wb", dir=admit_runtime_storage_path(shard_dir, directory=True),
                                             suffix=".tmp", delete=False) as f:
                staged.append(Path(f.name))
                with admit_runtime_storage_path(staged[0], directory=False).open("rb") as source:
                    shutil.copyfileobj(source, f)
                f.flush()
                os.fsync(f.fileno())

            for attempt in range(100):
                suffix = f"_{attempt}" if attempt else ""
                name = f"snapshot_{timestamp}{suffix}.json"
                snapshot_file = self.snapshot_dir / name
                shard_file = shard_dir / name
                self._admit_directories()
                for path in staged:
                    admit_runtime_storage_path(path, directory=False)
                # A hard link publishes a complete file without replacing an
                # existing destination. Each copy has its own staged inode.
                try:
                    os.link(staged[1], shard_file)
                except FileExistsError:
                    continue
                try:
                    os.link(staged[0], snapshot_file)
                except Exception as exc:
                    admit_runtime_storage_path(shard_file.parent, directory=True)
                    shard_file.unlink()
                    if isinstance(exc, FileExistsError):
                        continue
                    raise
                logger.info(f"Snapshot created: {snapshot_file} (backed to shard {shard_idx+1})")
                return str(snapshot_file)
            raise FileExistsError("Snapshot name retry limit reached")
        except Exception as e:
            logger.error("Failed to create snapshot (%s)", type(e).__name__)
            return ""
        finally:
            for path in staged:
                try:
                    admit_runtime_storage_path(path.parent, directory=True)
                    path.unlink()
                except (ContainedStartupError, OSError) as e:
                    logger.warning(f"Failed to remove snapshot staging file: {e}")

    def create_daily_snapshot(
        self,
        memory_data: List[Dict[str, Any]],
        vector_index_path: Optional[str] = None
    ) -> str:
        """
        Create daily snapshot (replaces previous daily snapshot).
        
        Args:
            memory_data: Memory entries
            vector_index_path: Optional vector index path
            
        Returns:
            Snapshot file path
        """
        staged = None
        try:
            self._admit_directories()
            now = datetime.now()
            timestamp = now.strftime("%Y%m%d")
            snapshot_file = admit_runtime_storage_path(
                self.snapshot_dir / f"daily_{timestamp}.json", directory=False
            )
            snapshot_data = {
                "timestamp": now.isoformat(),
                "memory_count": len(memory_data),
                "memories": memory_data,
                "snapshot_type": "daily",
                "vector_index_path": vector_index_path
            }
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=admit_runtime_storage_path(self.snapshot_dir, directory=True), suffix=".tmp",
                                             delete=False) as f:
                staged = Path(f.name)
                json.dump(snapshot_data, f, indent=2, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            self._read_snapshot(staged)
            self._admit_directories()
            admit_runtime_storage_path(staged, directory=False)
            admit_runtime_storage_path(snapshot_file, directory=False)
            os.replace(staged, snapshot_file)
            staged = None
        except Exception as e:
            logger.error("Failed to create daily snapshot (%s)", type(e).__name__)
            return ""
        finally:
            if staged is not None:
                try:
                    admit_runtime_storage_path(staged.parent, directory=True)
                    staged.unlink()
                except (ContainedStartupError, OSError) as e:
                    logger.warning(f"Failed to remove daily staging file: {e}")

        # Publication succeeded. Retention is best effort and must never
        # remove the same-day destination or a newer writer's dated backup.
        try:
            for old_snapshot in self._admitted_files(self.snapshot_dir, "daily_*.json"):
                date = old_snapshot.stem.removeprefix("daily_")
                if len(date) != 8 or not date.isascii() or not date.isdigit() or date >= timestamp:
                    continue
                try:
                    admit_runtime_storage_path(old_snapshot, directory=False).unlink(missing_ok=True)
                except (ContainedStartupError, OSError) as e:
                    logger.warning(f"Failed to retire daily snapshot {old_snapshot}: {e}")
        except OSError as e:
            logger.warning(f"Failed to enumerate old daily snapshots: {e}")
        logger.info(f"Daily snapshot created: {snapshot_file}")
        return str(snapshot_file)

    def load_snapshot(self, snapshot_path: str) -> Optional[Dict[str, Any]]:
        """
        Load a snapshot from file.
        
        Args:
            snapshot_path: Path to snapshot file
            
        Returns:
            Snapshot data or None if failed
        """
        try:
            snapshot_data = self._read_snapshot(snapshot_path)
            logger.info(f"Snapshot loaded: {snapshot_path}")
            return snapshot_data
        except Exception as e:
            logger.error("Failed to load snapshot (%s)", type(e).__name__)
            return None
            
    def get_latest_snapshot(self) -> Optional[str]:
        """Get path to latest snapshot."""
        snapshots = self._admitted_files(self.snapshot_dir, "snapshot_*.json")
        if not snapshots:
            return None
            
        # Sort by modification time
        snapshots.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return str(snapshots[0])
        
    def get_latest_daily_snapshot(self) -> Optional[str]:
        """Get the newest calendar-dated daily snapshot, regardless of mtime."""
        for path in sorted(self._admitted_files(self.snapshot_dir, "daily_*.json"), reverse=True):
            name = path.name
            date = name[6:-5]
            if name != f"daily_{date}.json" or len(date) != 8 or not date.isascii() or not date.isdigit():
                continue
            try:
                datetime.strptime(date, "%Y%m%d")
            except ValueError:
                continue
            try:
                if admit_runtime_storage_path(path, directory=False).is_file():
                    return str(path)
            except (ContainedStartupError, OSError):
                continue
        return None
        
    def list_snapshots(self, limit: int = 20) -> List[Dict[str, Any]]:
        """
        List available snapshots.
        
        Args:
            limit: Maximum number to return
            
        Returns:
            List of snapshot info
        """
        snapshots = self._admitted_files(self.snapshot_dir, "snapshot_*.json")
        snapshots.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        
        snapshot_info = []
        for snapshot_file in snapshots[:limit]:
            try:
                stat = snapshot_file.stat()
                snapshot_info.append({
                    "path": str(snapshot_file),
                    "created": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    "size": stat.st_size
                })
            except Exception:
                pass
                
        return snapshot_info
        
    def cleanup_old_snapshots(self):
        """Remove snapshots older than retention period."""
        cutoff_date = datetime.now() - timedelta(days=self.retention_days)
        
        removed_count = 0
        try:
            self._admit_directories()
        except ContainedStartupError:
            logger.warning("Snapshot retention refused: storage unavailable")
            return 0

        for directory in (self.snapshot_dir, *self.shard_dirs):
            for snapshot_file in self._admitted_files(directory, "snapshot_*.json"):
                try:
                    path = admit_runtime_storage_path(snapshot_file, directory=False)
                    file_date = datetime.fromtimestamp(path.stat().st_mtime)
                    if file_date < cutoff_date:
                        admit_runtime_storage_path(path, directory=False).unlink()
                        removed_count += 1
                except (ContainedStartupError, OSError) as e:
                    logger.warning(f"Failed to retire snapshot: {e}")

        if removed_count > 0:
            logger.info(f"Cleaned up {removed_count} old snapshots")
            
        return removed_count
        
    def restore_from_snapshot(
        self,
        snapshot_path: str,
        target_memory: Any
    ) -> bool:
        """
        Restore memory from snapshot.
        
        Args:
            snapshot_path: Path to snapshot file
            target_memory: MemoryCore instance to restore into
            
        Returns:
            True if successful
        """
        snapshot_data = self.load_snapshot(snapshot_path)
        if not snapshot_data:
            return False
            
        try:
            memories = snapshot_data.get("memories", [])
            
            # Only the existing healthy JSON commit boundary can certify restore.
            if __package__:
                from .memory import MemoryCore
            else:
                from memory import MemoryCore
            if type(target_memory) is not MemoryCore:
                raise RuntimeError("snapshot restore requires a JSON-only MemoryCore")
            if target_memory.restore_records(memories) is not True:
                return False

            logger.info(f"Restored {len(memories)} memories from snapshot")
            return True
            
        except Exception as e:
            logger.error("Failed to restore from snapshot (%s)", type(e).__name__)
            return False

