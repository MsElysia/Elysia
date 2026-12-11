"""Canonical snapshot envelope guard; only fictional disposable stores."""
import hashlib
import json
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(_ROOT / "project_guardian")]
    package.__package__ = "project_guardian"
    sys.modules["project_guardian"] = package

from project_guardian.memory_snapshot import MemorySnapshot


def _snapshot(tmp_path, payload):
    mgr = MemorySnapshot(str(tmp_path / "snapshots"), backup_shards=1)
    path = mgr.snapshot_dir / "snapshot_test.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return mgr, path


@pytest.mark.parametrize("payload", [
    [], "invalid", 1, False, {}, {"memory_count": 0},
    {"memories": None}, {"memories": {}}, {"memories": "invalid"},
    *[{"memories": [], "memory_count": count}
      for count in (4, -1, False, True, 0.0, "0", None, [], {})],
    {"memories": [{"thought": "fictional"}], "memory_count": 0},
])
def test_invalid_envelope_is_rejected(tmp_path, payload):
    mgr, path = _snapshot(tmp_path, payload)
    original = path.read_bytes()
    assert mgr.load_snapshot(str(path)) is None
    assert path.read_bytes() == original


@pytest.mark.parametrize("payload", [
    {"memories": [], "memory_count": 0},
    {"memories": []},
    {"memories": [{"thought": "fictional", "metadata": {"row": 3}}]},
    {"memories": [{"thought": "fictional"}], "memory_count": 1,
     "metadata": {"source": "synthetic.csv"}},
])
def test_valid_or_legacy_envelope_is_preserved(tmp_path, payload):
    mgr, path = _snapshot(tmp_path, payload)
    assert mgr.load_snapshot(str(path)) == payload


def _core(path):
    from project_guardian.memory import MemoryCore
    return MemoryCore(str(path), enable_timeline_logging=False,
                      enable_vector_search=False)


@pytest.mark.parametrize("fenced", [False, True], ids=["healthy", "fenced"])
def test_invalid_restore_never_attempts_memory_mutation(tmp_path, fenced):
    primary = tmp_path / "guardian_memory.json"
    records = [{"thought": "Fictional lighthouse observation", "category": "fact",
                "priority": 0.8, "timestamp": "2026-01-01T00:00:00",
                "metadata": {"source": "synthetic.csv", "row": n}}
               for n in range(1, 5)]
    original = (b'[{"thought":' if fenced else
                json.dumps(records, indent=2).encode("utf-8"))
    primary.write_bytes(original)
    target = _core(primary)
    assert target.persistence_blocked is fenced
    expected_digest = None if fenced else hashlib.sha256(original).digest()
    assert target._primary_digest == expected_digest
    expected_records = [] if fenced else records
    assert target.memory_log == expected_records
    mgr, snapshot = _snapshot(tmp_path, {"memory_count": 4, "memories": []})
    snapshot_bytes = snapshot.read_bytes()
    with patch.object(target, "forget", wraps=target.forget) as forget, \
         patch.object(target, "remember", wraps=target.remember) as remember, \
         patch.object(target, "_save", wraps=target._save) as save:
        result = mgr.restore_from_snapshot(str(snapshot), target)
    # Capture the actual outcomes before asserting so RED is diagnosable.
    actual = (result, forget.call_count, remember.call_count, save.call_count,
              primary.read_bytes() if primary.exists() else None)
    assert actual == (False, 0, 0, 0, original)
    assert snapshot.read_bytes() == snapshot_bytes
    assert target.memory_log == expected_records
    assert target._primary_digest == expected_digest
    assert target.persistence_blocked is fenced
    reopened = _core(primary)
    assert reopened.persistence_blocked is fenced
    assert reopened.memory_log == expected_records
    assert reopened._primary_digest == expected_digest
    assert primary.read_bytes() == original
