"""Exact JSON byte admission for disposable snapshot publication and restore."""
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from project_guardian import memory_snapshot as module
from project_guardian.memory import MemoryCore
from project_guardian.memory_snapshot import MemorySnapshot

OLD = [{"thought": "Synthetic previous record", "category": "fact",
        "metadata": {"id": "old"}}]
NEW = [{"thought": "NaN is a string – 水", "category": "fact", "priority": 0.75,
        "metadata": {"left": {"same": 1}, "right": {"same": 2},
                     "nested": [1, {"finite": -2.5e-10}], "literal": "Infinity"}}]
ROW = '{"thought":"synthetic replacement","category":"fact"}'
LIST = '[' + ROW + ']'

BAD = [
    ('duplicate-memories', '{"memories":[],"memories":'+LIST+',"memory_count":1}'),
    ('duplicate-memories-same', '{"memories":'+LIST+',"memories":'+LIST+',"memory_count":1}'),
    ('escaped-memories', r'{"mem\u006fries":[],"memories":'+LIST+',"memory_count":1}'),
    ('duplicate-count', '{"memories":'+LIST+',"memory_count":9,"memory_count":1}'),
    ('duplicate-count-same', '{"memories":'+LIST+',"memory_count":1,"memory_count":1}'),
    ('escaped-count', r'{"memories":'+LIST+r',"memory_\u0063ount":1,"memory_count":1}'),
    ('duplicate-thought', '{"memories":[{"thought":"first","thought":"later"}],"memory_count":1}'),
    ('duplicate-category', '{"memories":[{"thought":"replacement","category":"A","category":"B"}]}'),
    ('escaped-thought', r'{"memories":[{"thought":"first","th\u006fught":"later"}]}'),
    ('nested-duplicate', '{"memories":[{"thought":"replacement","metadata":{"nested":[{"x":1,"x":2}]}}]}'),
    ('escaped-nested', r'{"memories":[{"thought":"replacement","metadata":{"private":1,"pr\u0069vate":1}}]}'),
    ('ignored-duplicate', '{"memories":'+LIST+',"ignored":{"private":"first","private":"later"}}'),
]
for token in ("NaN", "Infinity", "-Infinity", "1e9999", "-1e9999"):
    BAD.extend([
        ("envelope-"+token, '{"memories":'+LIST+',"ignored":{"number":'+token+'}}'),
        ("record-"+token, '{"memories":[{"thought":"replacement","metadata":{"nested":[{"number":'+token+'}]}}]}'),
    ])


def core(path):
    return MemoryCore(str(path), enable_timeline_logging=False, enable_vector_search=False)


def store(tmp_path):
    path = tmp_path / "primary.json"
    path.write_bytes(json.dumps(OLD, indent=2).encode())
    target = core(path)
    mgr = MemorySnapshot(str(tmp_path / "snapshots"), backup_shards=1)
    return path, target, mgr


@pytest.mark.parametrize("kind", ["snapshot", "daily"])
@pytest.mark.parametrize("name,raw", BAD, ids=[x[0] for x in BAD])
def test_raw_ambiguous_snapshot_refused_before_restore(tmp_path, kind, name, raw, caplog):
    path, target, mgr = store(tmp_path)
    source = mgr.snapshot_dir / (kind + "_20260101.json")
    source.write_bytes(raw.encode())
    primary = path.read_bytes()
    digest = target._primary_digest
    with patch.object(target, "restore_records", wraps=target.restore_records) as restore:
        decoded = mgr.load_snapshot(str(source))
        result = mgr.restore_from_snapshot(str(source), target)
    actual = (decoded is None, result, restore.call_count,
              path.read_bytes() == primary, target.dump_all() == OLD,
              target._primary_digest == digest, target.persistence_blocked)
    assert actual == (True, False, 0, True, True, True, False)
    assert source.read_bytes() == raw.encode()
    fresh = core(path)
    assert fresh.dump_all() == OLD and fresh._primary_digest == digest
    assert not fresh.persistence_blocked
    assert "synthetic replacement" not in caplog.text


def files(root):
    return {str(p.relative_to(root)): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


INVALID_WRITES = [
    ("nan", {"nested": [float("nan")]}),
    ("inf", {"number": float("inf")}),
    ("negative-inf", {"number": -float("inf")}),
    ("integer-key", {1: "first", "1": "second"}),
    ("bool-key", {True: "first", "true": "second"}),
    ("null-key", {None: "first", "null": "second"}),
    ("float-key", {1.5: "first", "1.5": "second"}),
    ("nested-key", {"outer": [{1: "first", "1": "second"}]}),
    ("nonfinite-key", {float("inf"): "first"}),
]


@pytest.mark.parametrize("kind", ["regular", "daily"])
@pytest.mark.parametrize("name,bad", INVALID_WRITES, ids=[x[0] for x in INVALID_WRITES])
def test_invalid_writer_artifact_never_published(tmp_path, kind, name, bad):
    _, _, mgr = store(tmp_path)
    assert mgr.create_snapshot(OLD)
    assert mgr.create_daily_snapshot(OLD)
    older = mgr.snapshot_dir / "daily_20000101.json"
    older.write_text('{"memories":[]}')
    before = files(mgr.snapshot_dir)
    records = [{"thought": "synthetic replacement", "metadata": bad}]
    if kind == "regular":
        result = mgr.create_snapshot(records)
    else:
        result = mgr.create_daily_snapshot(records)
    assert (result, files(mgr.snapshot_dir)) == ("", before)


@pytest.mark.parametrize("name,bad", INVALID_WRITES, ids=[x[0] for x in INVALID_WRITES])
def test_regular_envelope_metadata_refused(tmp_path, name, bad):
    _, _, mgr = store(tmp_path)
    assert mgr.create_snapshot(OLD)
    before = files(mgr.snapshot_dir)
    assert mgr.create_snapshot(NEW, metadata=bad) == ""
    assert files(mgr.snapshot_dir) == before


@pytest.mark.parametrize("kind", ["regular", "daily"])
@pytest.mark.parametrize("raw", ['{"memories":[],"memories":[]}', '{"memories":[],"memory_count":5}',
                                 '{"memories":[],"extra":1e9999}'])
def test_exact_serialized_stage_validated_before_publish(tmp_path, monkeypatch, kind, raw):
    _, _, mgr = store(tmp_path)
    assert mgr.create_snapshot(OLD)
    assert mgr.create_daily_snapshot(OLD)
    before = files(mgr.snapshot_dir)
    calls = []
    def malformed_dump(data, stream, **kw):
        calls.append(True)
        stream.write(raw)
    monkeypatch.setattr(module.json, "dump", malformed_dump)
    result = (mgr.create_snapshot(NEW) if kind == "regular"
              else mgr.create_daily_snapshot(NEW))
    assert (result, calls, files(mgr.snapshot_dir)) == ("", [True], before)


@pytest.mark.parametrize("kind", ["regular", "daily", "legacy"])
@pytest.mark.parametrize("rows", [[], NEW], ids=["zero", "finite"])
def test_valid_exact_restore_and_reopen(tmp_path, kind, rows):
    path, target, mgr = store(tmp_path)
    if kind == "regular":
        source = Path(mgr.create_snapshot(rows, metadata={"note": "NaN", "finite": 1.25}))
        shard = mgr.shard_dirs[0] / source.name
        assert source.read_bytes() == shard.read_bytes()
        assert source.stat().st_ino != shard.stat().st_ino
    elif kind == "daily":
        source = Path(mgr.create_daily_snapshot(rows))
    else:
        source = mgr.snapshot_dir / "snapshot_legacy.json"
        source.write_text(json.dumps({"memories": rows}, ensure_ascii=False), encoding="utf-8")
    before = source.read_bytes()
    assert mgr.load_snapshot(str(source))["memories"] == rows
    assert mgr.restore_from_snapshot(str(source), target)
    assert target.dump_all() == rows and core(path).dump_all() == rows
    assert target._primary_digest == hashlib.sha256(path.read_bytes()).digest()
    assert source.read_bytes() == before


def test_serialization_failure_log_not_raw_metadata(tmp_path, monkeypatch, caplog):
    _, _, mgr = store(tmp_path)
    def fail(*a, **kw):
        raise ValueError("PRIVATE_SYNTHETIC_CONTENT_123")
    monkeypatch.setattr(module.json, "dump", fail)
    assert mgr.create_snapshot(NEW) == ""
    assert mgr.create_daily_snapshot(NEW) == ""
    assert "PRIVATE_SYNTHETIC_CONTENT_123" not in caplog.text


@pytest.mark.parametrize("kind", ["regular", "daily"])
def test_noncolliding_json_key_coercion_remains_compatible(tmp_path, kind):
    _, _, mgr = store(tmp_path)
    records = [{"thought": "synthetic", "metadata": {1: "integer", "other": True}}]
    source = (mgr.create_snapshot(records) if kind == "regular"
              else mgr.create_daily_snapshot(records))
    assert source
    assert mgr.load_snapshot(source)["memories"] == [
        {"thought": "synthetic", "metadata": {"1": "integer", "other": True}}]


@pytest.mark.parametrize("kind", ["snapshot", "daily"])
@pytest.mark.parametrize("mode", ["stale", "blocked"])
def test_ambiguous_snapshot_preserves_stale_or_blocked_target(tmp_path, kind, mode):
    path, target, mgr = store(tmp_path)
    if mode == "stale":
        peer = core(path)
        peer.remember("Synthetic newer generation", priority=0.9)
    else:
        path.write_bytes(b'{synthetic invalid primary')
        target = core(path)
        assert target.persistence_blocked
    raw = ('{"memories":[],"memories":' + LIST + '}').encode()
    source = mgr.snapshot_dir / (kind + "_20260101.json")
    source.write_bytes(raw)
    before = (path.read_bytes(), target.dump_all(), target._primary_digest,
              target.persistence_blocked)
    with patch.object(target, "restore_records", wraps=target.restore_records) as restore:
        assert mgr.restore_from_snapshot(str(source), target) is False
        assert restore.call_count == 0
    assert (path.read_bytes(), target.dump_all(), target._primary_digest,
            target.persistence_blocked) == before
    assert source.read_bytes() == raw
    fresh = core(path)
    if mode == "stale":
        assert fresh.dump_all() == peer.dump_all() and not fresh.persistence_blocked
    else:
        assert fresh.persistence_blocked
