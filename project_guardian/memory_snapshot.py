# project_guardian/memory_snapshot.py
# Memory Snapshot and Backup System
# Provides daily snapshots and backup shards for memory recovery

import os
import json
import tempfile
import stat
import shutil
import logging
from typing import Dict, Any, List, Optional
from datetime import datetime, timedelta
from pathlib import Path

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
        self.snapshot_dir = Path(snapshot_dir)
        self.backup_shards = backup_shards
        self.retention_days = retention_days
        
        # Ensure directories exist
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        
        # Create shard directories
        self.shard_dirs = []
        for i in range(backup_shards):
            shard_dir = self.snapshot_dir / f"shard_{i+1}"
            shard_dir.mkdir(parents=True, exist_ok=True)
            self.shard_dirs.append(shard_dir)
            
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
            # Stage independent copies outside the recovery glob before publishing.
            shard_idx = len(list(self.shard_dirs[0].glob("*.json"))) % self.backup_shards
            shard_dir = self.shard_dirs[shard_idx]
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=self.snapshot_dir, suffix=".tmp",
                                             delete=False) as f:
                staged.append(Path(f.name))
                json.dump(snapshot_data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            # Copy the serialized bytes, not the potentially mutable input.
            with tempfile.NamedTemporaryFile(mode="wb", dir=shard_dir,
                                             suffix=".tmp", delete=False) as f:
                staged.append(Path(f.name))
                with staged[0].open("rb") as source:
                    shutil.copyfileobj(source, f)
                f.flush()
                os.fsync(f.fileno())

            for attempt in range(100):
                suffix = f"_{attempt}" if attempt else ""
                name = f"snapshot_{timestamp}{suffix}.json"
                snapshot_file = self.snapshot_dir / name
                shard_file = shard_dir / name
                # A hard link publishes a complete file without replacing an
                # existing destination. Each copy has its own staged inode.
                try:
                    os.link(staged[1], shard_file)
                except FileExistsError:
                    continue
                try:
                    os.link(staged[0], snapshot_file)
                except Exception as exc:
                    shard_file.unlink()
                    if isinstance(exc, FileExistsError):
                        continue
                    raise
                logger.info(f"Snapshot created: {snapshot_file} (backed to shard {shard_idx+1})")
                return str(snapshot_file)
            raise FileExistsError("Snapshot name retry limit reached")
        except Exception as e:
            logger.error(f"Failed to create snapshot: {e}")
            return ""
        finally:
            for path in staged:
                try:
                    path.unlink()
                except OSError as e:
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
            now = datetime.now()
            timestamp = now.strftime("%Y%m%d")
            snapshot_file = self.snapshot_dir / f"daily_{timestamp}.json"
            snapshot_data = {
                "timestamp": now.isoformat(),
                "memory_count": len(memory_data),
                "memories": memory_data,
                "snapshot_type": "daily",
                "vector_index_path": vector_index_path
            }
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                             dir=self.snapshot_dir, suffix=".tmp",
                                             delete=False) as f:
                staged = Path(f.name)
                json.dump(snapshot_data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(staged, snapshot_file)
            staged = None
        except Exception as e:
            logger.error(f"Failed to create daily snapshot: {e}")
            return ""
        finally:
            if staged is not None:
                try:
                    staged.unlink()
                except OSError as e:
                    logger.warning(f"Failed to remove daily staging file: {e}")

        # Publication succeeded. Retention is best effort and must never
        # remove the same-day destination or a newer writer's dated backup.
        try:
            for old_snapshot in self.snapshot_dir.glob("daily_*.json"):
                date = old_snapshot.stem.removeprefix("daily_")
                if len(date) != 8 or not date.isascii() or not date.isdigit() or date >= timestamp:
                    continue
                try:
                    old_snapshot.unlink(missing_ok=True)
                except OSError as e:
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
            with open(snapshot_path, 'r', encoding='utf-8') as f:
                snapshot_data = json.load(f)
            if not isinstance(snapshot_data, dict) or not isinstance(snapshot_data.get("memories"), list):
                raise ValueError("Snapshot must contain a memories list")
            if "memory_count" in snapshot_data:
                count = snapshot_data["memory_count"]
                if type(count) is not int or count < 0 or count != len(snapshot_data["memories"]):
                    raise ValueError("Snapshot memory_count must match the memories list")
            logger.info(f"Snapshot loaded: {snapshot_path}")
            return snapshot_data
        except Exception as e:
            logger.error(f"Failed to load snapshot: {e}")
            return None
            
    def get_latest_snapshot(self) -> Optional[str]:
        """Get path to latest snapshot."""
        snapshots = list(self.snapshot_dir.glob("snapshot_*.json"))
        if not snapshots:
            return None
            
        # Sort by modification time
        snapshots.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return str(snapshots[0])
        
    def get_latest_daily_snapshot(self) -> Optional[str]:
        """Get the newest calendar-dated daily snapshot, regardless of mtime."""
        for path in sorted(self.snapshot_dir.glob("daily_*.json"), reverse=True):
            name = path.name
            date = name[6:-5]
            if name != f"daily_{date}.json" or len(date) != 8 or not date.isascii() or not date.isdigit():
                continue
            try:
                datetime.strptime(date, "%Y%m%d")
            except ValueError:
                continue
            try:
                if stat.S_ISREG(path.lstat().st_mode):
                    return str(path)
            except FileNotFoundError:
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
        snapshots = list(self.snapshot_dir.glob("snapshot_*.json"))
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
        for snapshot_file in self.snapshot_dir.glob("snapshot_*.json"):
            try:
                file_date = datetime.fromtimestamp(snapshot_file.stat().st_mtime)
                if file_date < cutoff_date:
                    snapshot_file.unlink()
                    removed_count += 1
            except Exception as e:
                logger.warning(f"Failed to remove old snapshot {snapshot_file}: {e}")
                
        # Also cleanup shard snapshots
        for shard_dir in self.shard_dirs:
            for snapshot_file in shard_dir.glob("snapshot_*.json"):
                try:
                    file_date = datetime.fromtimestamp(snapshot_file.stat().st_mtime)
                    if file_date < cutoff_date:
                        snapshot_file.unlink()
                        removed_count += 1
                except Exception as e:
                    logger.warning(f"Failed to remove old shard snapshot {snapshot_file}: {e}")
                    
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
            logger.error(f"Failed to restore from snapshot: {e}")
            return False

