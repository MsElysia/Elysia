"""Strict receipt/metadata admission on actual writer-generated disposable pairs."""
import hashlib
import json
from pathlib import Path

import pytest

from tests.test_vector_generation_publication import (
    persisted_faiss, state, assert_fenced, NEW,
)
from tests.test_memory_embedding_local_boundary import mv, vector, TEXT, offline
from tests.test_guardian_pending_rebuild_authority import recovery


def seeded(tmp_path):
    v = vector(tmp_path)
    assert v.add_memory(TEXT, priority=0.9, metadata={"nested": {"code": 2}}) == 0
    assert v._compatible_space()
    return v


def corrupt(v, case):
    receipt_path = Path(v.generation_path)
    metadata_path = Path(v.metadata_path)
    receipt = json.loads(receipt_path.read_text())
    if case == "duplicate_count":
        raw = '{"count":99,' + json.dumps(receipt)[1:]
    elif case == "escaped_count":
        raw = r'{"co\u0075nt":99,' + json.dumps(receipt)[1:]
    elif case == "duplicate_digest":
        raw = '{"metadata_sha256":"wrong",' + json.dumps(receipt)[1:]
    elif case == "bool_count":
        raw = json.dumps(dict(receipt, count=True))
    elif case == "float_count":
        raw = json.dumps(dict(receipt, count=1.0))
    elif case == "float_dimension":
        raw = json.dumps(dict(receipt, vector_dim=8.0))
    elif case in ("nested_duplicate", "nested_escaped", "nan", "overflow"):
        original = metadata_path.read_text()
        entry = {
            "nested_duplicate": '"code": 3, "code": 2',
            "nested_escaped": r'"c\u006fde": 3, "code": 2',
            "nan": '"code": NaN',
            "overflow": '"code": 1e999',
        }[case]
        modified = original.replace('"code": 2', entry)
        assert modified != original
        metadata_path.write_text(modified, encoding="utf-8")
        receipt["metadata_sha256"] = hashlib.sha256(metadata_path.read_bytes()).hexdigest()
        raw = json.dumps(receipt)
    else:
        raise AssertionError(case)
    receipt_path.write_text(raw, encoding="utf-8")


CASES = ["duplicate_count", "escaped_count", "duplicate_digest", "bool_count",
         "float_count", "float_dimension", "nested_duplicate", "nested_escaped",
         "nan", "overflow"]


@pytest.mark.parametrize("lazy", [False, True])
@pytest.mark.parametrize("case", CASES)
def test_ambiguous_generation_fenced_on_reopen(tmp_path, case, lazy):
    v = seeded(tmp_path)
    corrupt(v, case)
    bad = state(v)
    reopened = mv.VectorMemory(8, v.index_path, v.metadata_path, lazy=lazy)
    reopened.load_if_needed()
    assert_fenced(reopened)
    assert reopened.degraded and reopened.rebuild_pending
    assert not reopened.get_stats()["vector_generation_verified"]
    assert not reopened._automatic_rebuild_generation_eligible()
    assert state(reopened) == bad


@pytest.mark.parametrize("case", CASES)
def test_reobservation_fences_loaded_generation(tmp_path, case):
    v = seeded(tmp_path)
    corrupt(v, case)
    bad = state(v)
    # The existing automatic recovery boundary re-observes both persisted files.
    assert not v._automatic_rebuild_generation_eligible()
    assert v.degraded and v.rebuild_pending
    assert not v.get_stats()["vector_generation_verified"]
    assert_fenced(v)
    assert state(v) == bad


@pytest.mark.parametrize("case", ["malformed_receipt", "extra_field", "missing_field",
                                 "nonfinite_receipt", "malformed_metadata",
                                 "invalid_metadata_row", "nonfinite_nested"])
def test_malformed_or_wrong_shape_generation(tmp_path, case):
    v = seeded(tmp_path)
    rp, mp = Path(v.generation_path), Path(v.metadata_path)
    receipt = json.loads(rp.read_text())
    if case == "malformed_receipt":
        rp.write_text('{"count":1')
    elif case == "extra_field":
        rp.write_text(json.dumps(dict(receipt, extra="field")))
    elif case == "missing_field":
        del receipt["schema"]
        rp.write_text(json.dumps(receipt))
    elif case == "nonfinite_receipt":
        rp.write_text(json.dumps(dict(receipt, count=float("inf"))))
    else:
        raw = {"malformed_metadata": "[{", "invalid_metadata_row": "[3]",
               "nonfinite_nested": mp.read_text().replace('"code": 2', '"code": [-Infinity]')}[case]
        mp.write_text(raw)
        receipt["metadata_sha256"] = hashlib.sha256(mp.read_bytes()).hexdigest()
        rp.write_text(json.dumps(receipt))
    bad = state(v)
    reopened = vector(tmp_path)
    assert_fenced(reopened)
    assert not reopened.get_stats()["vector_generation_verified"]
    assert reopened.degraded and reopened.rebuild_pending
    assert state(reopened) == bad


@pytest.mark.parametrize("case", ["duplicate_count", "escaped_count", "duplicate_digest",
                                 "bool_count", "float_count", "float_dimension"])
def test_receipt_publication_readback_refuses_ambiguity(tmp_path, monkeypatch, case):
    v = seeded(tmp_path)
    real_write = v._atomic_write_json
    injected = []

    def write(path, payload):
        real_write(path, payload)
        if path == v.generation_path:
            corrupt(v, case)
            injected.append(state(v))

    monkeypatch.setattr(v, "_atomic_write_json", write)
    result = v.rebuild_from_memories([{"thought": NEW, "metadata": {"nested": {"code": 2}}}])
    assert len(injected) == 1
    assert not result["vector_rebuild_success"]
    assert not v.get_stats()["vector_generation_verified"]
    assert_fenced(v)
    reopened = vector(tmp_path)
    assert_fenced(reopened)
    assert state(reopened) == injected[0]
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("replacement", ['"code": 3, "code": 2',
                                         r'"c\u006fde": 3, "code": 2',
                                         '"code": NaN', '"code": 1e999',
                                         '"code": 2.0', '"code": 7'])
def test_ambiguous_or_altered_metadata_stage_cannot_replace_pair(tmp_path, monkeypatch, replacement):
    v = seeded(tmp_path)
    old = state(v)
    real_write = v._atomic_write_json
    injected = []

    def write(path, payload):
        real_write(path, payload)
        if isinstance(payload, list):
            p = Path(path)
            raw = p.read_text()
            changed = raw.replace('"code": 2', replacement)
            assert changed != raw
            p.write_text(changed)
            injected.append(True)

    monkeypatch.setattr(v, "_atomic_write_json", write)
    result = v.rebuild_from_memories([{"thought": NEW, "metadata": {"nested": {"code": 2}}}])
    assert injected == [True]
    assert not result["vector_rebuild_success"]
    assert_fenced(v)
    assert state(v) == old
    reopened = vector(tmp_path)
    assert reopened._compatible_space() and reopened.search(TEXT)
    assert not list(tmp_path.glob("*.tmp"))


INVALID = [
    {1: "first", "1": "second"},
    {True: "first", "true": "second"},
    {None: "first", "null": "second"},
    {1.5: "first", "1.5": "second"},
    {"\U0001f600": "first", "\ud83d\ude00": "second"},
    {"unsupported": float("nan")},
    {"unsupported": float("inf")},
    {"unsupported": float("-inf")},
]


@pytest.mark.parametrize("invalid", INVALID, ids=[
    "int-key", "bool-key", "null-key", "float-key", "unicode-key",
    "nan", "infinity", "negative-infinity",
])
@pytest.mark.parametrize("operation", ["add", "rebuild"])
def test_invalid_nested_writer_input_preserves_confirmed_pair(tmp_path, operation, invalid):
    v = seeded(tmp_path)
    old = state(v)
    old_metadata = json.loads(Path(v.metadata_path).read_text())
    nested = {"outer": [{"inner": invalid}]}
    if operation == "add":
        assert v.add_memory(NEW, priority=0.9, metadata=nested) is None
        assert not v.degraded and not v.rebuild_pending
    else:
        result = v.rebuild_from_memories([{"thought": NEW, "metadata": nested}])
        assert not result["vector_rebuild_success"]
        assert v.degraded and v.rebuild_pending
    assert state(v) == old and not list(tmp_path.glob("*.tmp"))
    # The confirmed old generation was never replaced or mutated.
    assert v.get_stats()["vector_generation_verified"]
    assert v.index.ntotal == 1 and v.metadata == old_metadata
    assert v._compatible_space()
    reopened = vector(tmp_path)
    assert reopened._compatible_space() and reopened.search(TEXT)


@pytest.mark.parametrize("operation", ["add", "rebuild"])
def test_nonfinite_priority_refused_before_publication(tmp_path, operation):
    v = seeded(tmp_path)
    old = state(v)
    if operation == "add":
        assert v.add_memory(NEW, priority=float("inf")) is None
    else:
        assert not v.rebuild_from_memories([{"thought": NEW, "priority": float("nan")}])["vector_rebuild_success"]
    assert state(v) == old


@pytest.mark.parametrize("lazy", [False, True])
def test_valid_nested_writer_compatible_metadata_roundtrip(tmp_path, lazy):
    v = vector(tmp_path)
    nested = {"unicode": "café 🌱", "bool": True, "null": None,
              "num": 1.25, "tuple": ("one", 2), "keys": {7: "seven", None: "nil"}}
    expected = json.loads(json.dumps(nested))
    assert v.add_memory(TEXT, priority=0.9, metadata=nested) == 0
    assert v.get_by_id(0)["metadata"] == expected
    assert v._automatic_rebuild_generation_eligible()
    old = state(v)
    reopened = mv.VectorMemory(8, v.index_path, v.metadata_path, lazy=lazy)
    assert reopened.search(TEXT)[0]["metadata"] == expected
    assert reopened._automatic_rebuild_generation_eligible()
    assert state(reopened) == old
    # Deliberate rebuild and clear preserve the receipt-bound contract.
    assert reopened.rebuild_from_memories([{"thought": NEW, "metadata": nested}])["vector_rebuild_success"]
    assert reopened.get_by_id(0)["metadata"] == expected
    assert vector(tmp_path).search(NEW)[0]["metadata"] == expected
    reopened.clear()
    empty = vector(tmp_path)
    assert empty._compatible_space() and empty._automatic_rebuild_generation_eligible()
    assert empty.metadata == [] and empty.index.ntotal == 0


@pytest.mark.parametrize("case", ["duplicate_count", "nested_duplicate"])
@pytest.mark.parametrize("lazy", [False, True])
def test_authoritative_primary_fallback(tmp_path, lazy, case):
    config = {"vector_dim": 8, "index_path": str(tmp_path / "index"),
              "metadata_path": str(tmp_path / "metadata")}
    primary = str(tmp_path / "primary.json")
    m = mv.EnhancedMemoryCore(primary, vector_config=config)
    m.remember(TEXT, "fact", 0.9, {"nested": {"code": 2}})
    assert m.vector_memory._compatible_space()
    corrupt(m.vector_memory, case)
    before = state(m.vector_memory)
    primary_before = Path(primary).read_bytes()
    reopened = mv.EnhancedMemoryCore(primary, vector_config=config, lazy_vector=lazy)
    st = reopened.get_memory_state(load_if_needed=True)
    assert st["memory_count_authoritative"] and st["memory_count"] == 1
    assert not st["vector_count_authoritative"] and st["vector_recall_status"] == "unverified_generation"
    recalled = reopened.search_memories("lighthouse")
    assert recalled[0]["thought"] == TEXT and recalled[0]["search_method"] == "keyword"
    assert state(reopened.vector_memory) == before
    assert Path(primary).read_bytes() == primary_before


@pytest.mark.parametrize("case", ["duplicate_count", "escaped_count", "bool_count",
                                 "float_dimension", "duplicate_metadata"])
def test_actual_guardian_auto_recovery_refuses_changed_loaded_pair(recovery, case):
    vm = recovery.memory.vector_memory
    if case == "duplicate_metadata":
        path = Path(vm.metadata_path)
        before = path.read_text()
        after = before.replace('"source": "current"', '"source": "wrong", "source": "current"')
        assert after != before
        path.write_text(after)
        receipt_path = Path(vm.generation_path)
        receipt = json.loads(receipt_path.read_text())
        receipt["metadata_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        receipt_path.write_text(json.dumps(receipt))
    else:
        corrupt(vm, case)
    bad = state(vm)
    primary_before = recovery.path.read_bytes()
    vm.rebuild_pending = True
    result = recovery.run(recovery.memory)
    assert not result["attempted"] and not result["success"]
    assert vm.degraded and not vm.get_stats()["vector_generation_verified"]
    assert_fenced(vm)
    assert state(vm) == bad and recovery.path.read_bytes() == primary_before


@pytest.mark.parametrize("lazy", [False, True])
def test_boolean_dimension_not_integer_one(tmp_path, monkeypatch, lazy):
    import numpy as np
    from tests.test_memory_embedding_local_boundary import Index, loader

    # Use the same persisted index fixture at dimension one, where True == 1.
    def read_index(path):
        result = Index(1)
        result.rows = json.loads(Path(path).read_text())
        return result
    monkeypatch.setattr(mv.faiss, "read_index", read_index)
    loader(monkeypatch, lambda text: np.ones(1))
    v = mv.VectorMemory(1, str(tmp_path / "index"), str(tmp_path / "metadata"))
    assert v.add_memory(TEXT, priority=0.9) == 0
    receipt_path = Path(v.generation_path)
    receipt = json.loads(receipt_path.read_text())
    receipt_path.write_text(json.dumps(dict(receipt, vector_dim=True)))
    bad = state(v)
    reopened = mv.VectorMemory(1, v.index_path, v.metadata_path, lazy=lazy)
    reopened.load_if_needed()
    assert_fenced(reopened)
    assert not reopened._generation_verified and reopened.degraded and reopened.rebuild_pending
    assert state(reopened) == bad
