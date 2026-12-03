"""Issue #250: startup recovery must not overwrite a newer healthy primary.

Binds restore authorization to the corrupt primary generation inspected during
preflight and revalidates that generation under the MemoryCore process lock
used for replacement. Uses real filesystem, MemoryCore, and snapshot restore
with disposable synthetic records only.
"""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import pytest

from project_guardian.contained_startup import (
    RESTORE_MARKER_NAME,
    ContainedStartupError,
    preflight_memory_store,
)
from project_guardian.memory import MemoryCore
from project_guardian.memory_snapshot import MemorySnapshot
from tests.test_contained_startup_memory_recovery import (
    SOURCE,
    _config,
    _corrupt,
    _facts,
    _marker,
    _seed_store_and_snapshot,
    _sidecars,
    disposable,
)


def test_healthy_repair_after_preflight_is_not_replaced(disposable, monkeypatch):
    """Exact #250 interleaving: peer repairs after authorization, before replace."""
    cfg = _config(disposable)
    primary, _ = _seed_store_and_snapshot(cfg)
    original = primary.read_bytes()
    damaged = _corrupt(primary)
    _marker(cfg).touch()
    restore = MemorySnapshot.restore_from_snapshot
    peer_bytes = []

    def repair_before_restore(self, snapshot_path, target, *args, **kwargs):
        primary.write_bytes(original)
        peer = MemoryCore(str(primary), enable_timeline_logging=False)
        peer.remember("A fictional peer repaired the canal log.", "canal", 0.7)
        peer_bytes.append(primary.read_bytes())
        return restore(self, snapshot_path, target, *args, **kwargs)

    monkeypatch.setattr(MemorySnapshot, "restore_from_snapshot", repair_before_restore)
    report = preflight_memory_store(cfg)

    assert peer_bytes, report
    assert primary.read_bytes() == peer_bytes[0], report
    assert report["status"] == "aborted_generation_conflict", report
    assert report["status"] != "restored"
    assert report["restore"]["generation_conflict"] is True
    assert report["preserved_original"] is None
    assert _sidecars(primary) == []
    assert not _marker(cfg).exists()
    assert Path(report["marker"]).name.startswith(f"{RESTORE_MARKER_NAME}.conflicted-")
    reloaded = MemoryCore(str(primary), enable_timeline_logging=False)
    assert not reloaded.persistence_blocked
    assert any("peer repaired the canal log" in m["thought"] for m in reloaded.memory_log)
    # Damaged authorized generation was never displaced into a sidecar.
    assert damaged not in {sidecar.read_bytes() for sidecar in primary.parent.glob(f"{primary.name}.*")}


def test_normal_recovery_from_corrupted_primary(disposable):
    cfg = _config(disposable)
    primary, snap = _seed_store_and_snapshot(cfg)
    damaged = _corrupt(primary)
    _marker(cfg).touch()

    report = preflight_memory_store(cfg)

    assert report["status"] == "restored"
    assert report["memory_count"] == 4
    assert report["restore"]["source_path"] == snap
    assert report["restore"]["generation_conflict"] is False
    assert report["authorized_primary_digest"] == hashlib.sha256(damaged).hexdigest()
    assert not _marker(cfg).exists()
    assert Path(report["marker"]).name.startswith(f"{RESTORE_MARKER_NAME}.consumed-")
    sidecars = _sidecars(primary)
    assert len(sidecars) == 1 and sidecars[0].read_bytes() == damaged
    reloaded = MemoryCore(str(primary), enable_timeline_logging=False)
    assert not reloaded.persistence_blocked
    assert len(_facts(reloaded)) == 4


def test_peer_changes_primary_generation_before_replace(disposable, monkeypatch):
    cfg = _config(disposable)
    primary, _ = _seed_store_and_snapshot(cfg)
    _corrupt(primary)
    _marker(cfg).touch()
    restore = MemorySnapshot.restore_from_snapshot
    peer_bytes = []

    def rewrite_before_restore(self, snapshot_path, target, *args, **kwargs):
        # Different generation: still unreadable, but not the authorized bytes.
        primary.write_bytes(b'[{"thought": "partial rewrite without closing"')
        peer_bytes.append(primary.read_bytes())
        return restore(self, snapshot_path, target, *args, **kwargs)

    monkeypatch.setattr(MemorySnapshot, "restore_from_snapshot", rewrite_before_restore)

    with pytest.raises(ContainedStartupError) as exc:
        preflight_memory_store(cfg)

    assert "changed after restore authorization" in str(exc.value)
    assert primary.read_bytes() == peer_bytes[0]
    assert _sidecars(primary) == []
    assert not _marker(cfg).exists()
    conflicted = list(primary.parent.glob(f"{RESTORE_MARKER_NAME}.conflicted-*"))
    assert len(conflicted) == 1


def test_two_simultaneous_recovery_attempts_preserve_winner(disposable):
    cfg = _config(disposable)
    primary, snap = _seed_store_and_snapshot(cfg)
    damaged = _corrupt(primary)
    authorized = hashlib.sha256(damaged).digest()
    _marker(cfg).touch()

    first = MemoryCore(str(primary), enable_timeline_logging=False)
    second = MemoryCore(str(primary), enable_timeline_logging=False)
    mgr_a = MemorySnapshot(**cfg["snapshot_config"])
    mgr_b = MemorySnapshot(**cfg["snapshot_config"])
    results = {}
    barrier = threading.Barrier(2)

    def worker(name, mgr, target):
        barrier.wait()
        results[name] = mgr.restore_from_snapshot(
            snap,
            target,
            expected_primary_digest=authorized,
        )

    threads = [
        threading.Thread(target=worker, args=("a", mgr_a, first)),
        threading.Thread(target=worker, args=("b", mgr_b, second)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results.values()) == [False, True]
    winner = mgr_a if results["a"] else mgr_b
    loser = mgr_b if results["a"] else mgr_a
    assert winner.last_restore_report["generation_conflict"] is False
    assert loser.last_restore_report["generation_conflict"] is True
    assert loser.last_restore_report["preserved_original"] is None
    reloaded = MemoryCore(str(primary), enable_timeline_logging=False)
    assert not reloaded.persistence_blocked
    assert len(_facts(reloaded)) == 4
    sidecars = _sidecars(primary)
    assert len(sidecars) == 1 and sidecars[0].read_bytes() == damaged
    # Winner's restored records and metadata survived; loser's abort left them alone.
    hit = reloaded.search_memories("summer level", limit=1)[0]
    assert hit["metadata"]["source"] == SOURCE
    assert hit["metadata"]["supersedes"] == "level#1"


def test_valid_recovery_marker_still_required(disposable):
    cfg = _config(disposable)
    primary, snap = _seed_store_and_snapshot(cfg)
    damaged = _corrupt(primary)

    with pytest.raises(ContainedStartupError) as exc:
        preflight_memory_store(cfg)

    assert RESTORE_MARKER_NAME in str(exc.value)
    assert snap in str(exc.value)
    assert primary.read_bytes() == damaged
    assert _sidecars(primary) == []
    assert not _marker(cfg).exists()


def test_interrupted_recovery_requires_fresh_marker(disposable, monkeypatch):
    cfg = _config(disposable)
    primary, _ = _seed_store_and_snapshot(cfg)
    original = primary.read_bytes()
    _corrupt(primary)
    _marker(cfg).touch()
    restore = MemorySnapshot.restore_from_snapshot

    def peer_repairs_then_restore(self, snapshot_path, target, *args, **kwargs):
        primary.write_bytes(original)
        peer = MemoryCore(str(primary), enable_timeline_logging=False)
        peer.remember("Interrupted recovery left a healthy primary.", "canal", 0.7)
        return restore(self, snapshot_path, target, *args, **kwargs)

    monkeypatch.setattr(MemorySnapshot, "restore_from_snapshot", peer_repairs_then_restore)
    first = preflight_memory_store(cfg)
    assert first["status"] == "aborted_generation_conflict"
    healthy = primary.read_bytes()
    assert not _marker(cfg).exists()

    # A later launch with a healthy store ignores a stale/new marker without restore.
    _marker(cfg).touch()
    second = preflight_memory_store(cfg)
    assert second["status"] == "readable"
    assert primary.read_bytes() == healthy
    assert Path(second["marker"]).name.startswith(f"{RESTORE_MARKER_NAME}.ignored-")

    # End the interleaving hook. A later corruption still needs a fresh marker,
    # and with consent the normal restore path must succeed again.
    monkeypatch.setattr(MemorySnapshot, "restore_from_snapshot", restore)
    damaged_again = _corrupt(primary)
    with pytest.raises(ContainedStartupError) as exc:
        preflight_memory_store(cfg)
    assert RESTORE_MARKER_NAME in str(exc.value)
    assert primary.read_bytes() == damaged_again
    _marker(cfg).touch()
    third = preflight_memory_store(cfg)
    assert third["status"] == "restored"
    assert third["memory_count"] == 4
    assert Path(third["marker"]).name.startswith(f"{RESTORE_MARKER_NAME}.consumed-")


def test_recovery_preserves_records_metadata_and_damaged_evidence(disposable):
    cfg = _config(disposable)
    primary, snap = _seed_store_and_snapshot(cfg)
    snap_memories = json.loads(Path(snap).read_text(encoding="utf-8"))["memories"]
    damaged = _corrupt(primary)
    _marker(cfg).touch()

    report = preflight_memory_store(cfg)

    assert report["status"] == "restored"
    sidecars = _sidecars(primary)
    assert len(sidecars) == 1
    assert sidecars[0].read_bytes() == damaged
    assert report["preserved_original"] == str(sidecars[0])
    reloaded = MemoryCore(str(primary), enable_timeline_logging=False)
    assert [m["thought"] for m in reloaded.memory_log] == [m["thought"] for m in snap_memories]
    assert [m.get("metadata") for m in reloaded.memory_log] == [m.get("metadata") for m in snap_memories]
    assert [m.get("time") for m in reloaded.memory_log] == [m.get("time") for m in snap_memories]
