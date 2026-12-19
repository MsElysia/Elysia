"""Stable snapshot storage admission using only disposable synthetic files."""
import json
import os
from datetime import datetime
from pathlib import Path

import pytest

from project_guardian.contained_startup import (
    ContainedStartupError, build_contained_startup_config,
)
from project_guardian.memory_snapshot import MemorySnapshot

ROWS = [{"thought": "Synthetic backup record"}]


def redirect(path, separate, *, hard=False, directory=False):
    try:
        if hard:
            os.link(separate, path)
        else:
            path.symlink_to(separate, target_is_directory=directory)
    except (OSError, NotImplementedError):
        pytest.skip("Native link fixture unavailable")


def state(root):
    # Do not traverse links; capture directory names and ordinary file bytes.
    return {str(p.relative_to(root)): (
        ("link", str(p.readlink())) if p.is_symlink() else
        ("directory",) if p.is_dir() else ("file", p.read_bytes())
    ) for p in root.rglob("*")}


def test_configured_shard_redirect_after_init(tmp_path):
    config = build_contained_startup_config(tmp_path / "contained")
    manager = MemorySnapshot(**config["snapshot_config"])
    assert manager.create_snapshot(ROWS)
    shard = manager.shard_dirs[0]
    separate = tmp_path / "separate"
    shard.rename(separate)
    (separate / "sentinel").write_bytes(b"synthetic unrelated")
    redirect(shard, separate, directory=True)
    before = state(tmp_path)
    assert manager.create_snapshot(ROWS) == ""
    assert state(tmp_path) == before


def test_constructor_checks_all_shards_before_mkdir(tmp_path):
    root = tmp_path / "snapshots"
    root.mkdir()
    separate = tmp_path / "separate"
    separate.mkdir()
    redirect(root / "shard_2", separate, directory=True)
    before = state(tmp_path)
    with pytest.raises(ContainedStartupError):
        MemorySnapshot(root, backup_shards=2)
    assert state(tmp_path) == before


def test_constructor_rejects_redirected_parent(tmp_path):
    separate = tmp_path / "separate"
    separate.mkdir()
    root = tmp_path / "redirect"
    redirect(root, separate, directory=True)
    before = state(tmp_path)
    with pytest.raises(ContainedStartupError):
        MemorySnapshot(root / "snapshots")
    assert state(tmp_path) == before


def test_root_redirect_refuses_publication_and_retention(tmp_path):
    manager = MemorySnapshot(tmp_path / "snapshots", retention_days=0)
    assert manager.create_snapshot(ROWS)
    assert manager.create_daily_snapshot(ROWS)
    separate = tmp_path / "separate"
    manager.snapshot_dir.rename(separate)
    redirect(manager.snapshot_dir, separate, directory=True)
    before = state(tmp_path)
    assert manager.create_snapshot(ROWS) == ""
    assert manager.create_daily_snapshot(ROWS) == ""
    assert manager.cleanup_old_snapshots() == 0
    assert manager.get_latest_snapshot() is None
    assert manager.get_latest_daily_snapshot() is None
    assert manager.list_snapshots() == []
    assert state(tmp_path) == before


@pytest.mark.parametrize("hard", [False, True])
def test_daily_destination_refused(tmp_path, hard):
    manager = MemorySnapshot(tmp_path / "snapshots")
    separate = tmp_path / "separate.json"
    separate.write_bytes(b"synthetic unrelated")
    name = datetime.now().strftime("daily_%Y%m%d.json")
    redirect(manager.snapshot_dir / name, separate, hard=hard)
    before = state(tmp_path)
    assert manager.create_daily_snapshot(ROWS) == ""
    assert state(tmp_path) == before


@pytest.mark.parametrize("hard", [False, True])
def test_inadmissible_snapshot_not_loaded_listed_or_retired(tmp_path, hard):
    manager = MemorySnapshot(tmp_path / "snapshots", retention_days=0)
    separate = tmp_path / "separate.json"
    separate.write_text(json.dumps({"memories": ROWS}), encoding="utf-8")
    redirect(manager.snapshot_dir / "snapshot_bad.json", separate, hard=hard)
    path = manager.snapshot_dir / "snapshot_bad.json"
    before = state(tmp_path)
    assert manager.load_snapshot(str(path)) is None
    assert manager.get_latest_snapshot() is None
    assert manager.list_snapshots() == []
    assert manager.cleanup_old_snapshots() == 0
    assert state(tmp_path) == before


def test_retention_refuses_redirected_shard_before_any_delete(tmp_path):
    manager = MemorySnapshot(tmp_path / "snapshots", retention_days=0)
    assert manager.create_snapshot(ROWS)
    shard = manager.shard_dirs[0]
    separate = tmp_path / "separate"
    shard.rename(separate)
    redirect(shard, separate, directory=True)
    before = state(tmp_path)
    assert manager.cleanup_old_snapshots() == 0
    assert state(tmp_path) == before


def test_daily_retention_skips_bad_leaf_and_keeps_normal_recovery(tmp_path):
    manager = MemorySnapshot(tmp_path / "snapshots", backup_shards=2)
    separate = tmp_path / "separate.json"
    separate.write_text(json.dumps({"memories": ROWS}), encoding="utf-8")
    bad = manager.snapshot_dir / "daily_20000101.json"
    redirect(bad, separate)
    old = manager.snapshot_dir / "daily_20000102.json"
    old.write_text('{"memories": []}', encoding="utf-8")
    snapshot = manager.create_snapshot(ROWS)
    daily = manager.create_daily_snapshot(ROWS)
    assert snapshot and daily and bad.is_symlink() and not old.exists()
    reopened = MemorySnapshot(manager.snapshot_dir, backup_shards=2)
    assert reopened.load_snapshot(snapshot)["memories"] == ROWS
    assert reopened.load_snapshot(daily)["memories"] == ROWS
    assert reopened.load_snapshot(str(separate))["memories"] == ROWS
    assert reopened.get_latest_daily_snapshot() == daily
    shard = reopened.shard_dirs[0] / Path(snapshot).name
    assert shard.read_bytes() == Path(snapshot).read_bytes()
    assert shard.stat().st_ino != Path(snapshot).stat().st_ino
    assert not list(manager.snapshot_dir.rglob("*.tmp"))
