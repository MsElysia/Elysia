"""Consolidation/cleanup never reports unsaved removals and tolerates aware stamps.

Exercises ``MemoryCore.consolidate()`` / ``cleanup_old_memories()`` -- the exact
methods monitoring.py, runtime_health.py and ui_control_panel.py call -- over
the current MemoryCore with disposable JSON stores only. Fictional example:
the Pinecrest Allotment Society seed ledger.
"""
from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(_ROOT / "project_guardian")]
    package.__package__ = "project_guardian"
    sys.modules["project_guardian"] = package

from project_guardian.memory import MemoryCore
from project_guardian.memory_cleanup import MemoryCleanup, _parse_memory_time

OLD_SOURCE = "seed-ledger-2025.csv"
NEW_SOURCE = "seed-ledger-2026.csv"


def _old_stamp(days_ago, *, utc_z=False, offset=None):
    moment = (datetime.now() - timedelta(days=days_ago)).replace(microsecond=0)
    if utc_z:
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    if offset:
        return moment.isoformat() + offset
    return moment.isoformat()


def _ledger_entry(index, stamp, priority=0.4):
    return {
        "time": stamp,
        "thought": f"Plot {10 + index}: sowed Pinecrest heirloom carrot row {index}",
        "category": "ledger",
        "priority": priority,
        "metadata": {"source": OLD_SOURCE, "row": index},
    }


def _seed(path, entries):
    path.write_text(json.dumps(entries, indent=2), encoding="utf-8")


def _open(path):
    return MemoryCore(
        filepath=str(path),
        enable_timeline_logging=False,
        enable_vector_search=False,
    )


def _disk(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _recent_facts(memory):
    memory.remember(
        "Plot 7 row spacing for Pinecrest carrots is 30 cm", "ledger", 0.6,
        {"source": NEW_SOURCE, "fact_id": "spacing", "revision": 1},
    )
    memory.remember(
        "Plot 7 row spacing for Pinecrest carrots is 25 cm (corrected)", "ledger", 0.9,
        {"source": NEW_SOURCE, "fact_id": "spacing", "revision": 2, "supersedes": "spacing#1"},
    )
    memory.remember(
        "Pinecrest seed swap is on the second Saturday of March", "ledger", 0.7,
        {"source": NEW_SOURCE, "fact_id": "swap", "revision": 1},
    )


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "guardian_memory.json"
    _seed(path, [_ledger_entry(i, _old_stamp(90 + i)) for i in range(5)])
    memory = _open(path)
    _recent_facts(memory)
    assert len(memory.memory_log) == 8
    return path, memory


# --- _parse_memory_time ----------------------------------------------------

@pytest.mark.parametrize(
    "value",
    ["2025-01-15T06:40:00Z", "2025-01-15T06:40:00+00:00", "2025-01-15T08:40:00+02:00"],
)
def test_parse_memory_time_normalizes_aware_stamps_to_naive(value):
    parsed = _parse_memory_time(value, datetime.now())
    assert parsed.tzinfo is None
    # comparable against a naive cutoff without TypeError
    assert parsed < datetime.now()


@pytest.mark.parametrize("value", ["", "   ", None, 42, "not-a-date", "2025-99-99"])
def test_parse_memory_time_falls_back_to_recent_for_malformed(value):
    fallback = datetime(2030, 1, 1, 12, 0, 0)
    assert _parse_memory_time(value, fallback) is fallback


def test_parse_memory_time_keeps_naive_local_stamp():
    stamp = "2025-03-04T05:06:07.123456"
    assert _parse_memory_time(stamp, datetime.now()) == datetime.fromisoformat(stamp)


# --- consolidate_memories: aware stamps -----------------------------------

def test_consolidate_tolerates_imported_z_stamp(tmp_path):
    path = tmp_path / "guardian_memory.json"
    entries = [_ledger_entry(i, _old_stamp(90 + i)) for i in range(5)]
    entries[2]["time"] = _old_stamp(92, utc_z=True)
    entries[3]["time"] = _old_stamp(93, offset="+00:00")
    _seed(path, entries)
    memory = _open(path)
    _recent_facts(memory)

    result = memory.consolidate(max_memories=3, keep_recent_days=30)

    assert result["action"] == "consolidated"
    assert result["action_taken"] is True
    assert result["persisted"] is True
    assert result["removed"] == 5
    assert result["final_count"] == 3
    assert len(memory.memory_log) == 3
    assert len(_disk(path)) == 3
    assert not memory.persistence_blocked


def test_consolidate_keeps_recent_aware_stamp(tmp_path):
    path = tmp_path / "guardian_memory.json"
    entries = [_ledger_entry(i, _old_stamp(90 + i)) for i in range(4)]
    entries.append(_ledger_entry(9, _old_stamp(2, utc_z=True), priority=0.2))
    _seed(path, entries)
    memory = _open(path)

    result = memory.consolidate(max_memories=2, keep_recent_days=30)

    assert result["action"] == "consolidated"
    kept = [m["metadata"]["row"] for m in memory.memory_log]
    assert kept == [9]
    assert _disk(path) == memory.memory_log


# --- consolidate_memories: persistence ------------------------------------

def test_consolidate_success_reports_persisted_and_survives_restart(ledger):
    path, memory = ledger
    before_disk = len(_disk(path))

    result = memory.consolidate(max_memories=3, keep_recent_days=30)

    assert before_disk == 8
    assert result["action"] == "consolidated"
    assert result["persisted"] is True
    assert result["removed"] == 5
    restarted = _open(path)
    assert len(restarted.memory_log) == 3
    hits = restarted.search_memories("row spacing", limit=5)
    assert hits[0]["thought"].endswith("25 cm (corrected)")
    assert hits[0]["metadata"]["source"] == NEW_SOURCE
    assert hits[0]["metadata"]["supersedes"] == "spacing#1"


def test_consolidate_failed_save_restores_memory_and_leaves_disk_untouched(ledger, monkeypatch):
    path, memory = ledger
    before_log = list(memory.memory_log)
    before_bytes = path.read_bytes()

    def failing_save():
        raise OSError("synthetic full disk")

    monkeypatch.setattr(memory, "_save", failing_save)
    result = memory.consolidate(max_memories=3, keep_recent_days=30)

    assert result["action"] == "error"
    assert result["action_taken"] is False
    assert result["no_op_reason"] == "save_failed"
    assert result["persisted"] is False
    assert result["removed"] == 0
    assert result["final_count"] == 8
    assert result["vector_rebuild_status"] == "not_attempted"
    assert "5 removals not persisted" in result["error"]
    assert memory.memory_log == before_log
    assert path.read_bytes() == before_bytes
    assert len(_open(path).memory_log) == 8


def test_consolidate_fenced_stale_writer_keeps_full_live_history(ledger):
    """Another MemoryCore (e.g. the pilot adapter process) committed first."""
    path, memory = ledger
    peer = _open(path)
    peer.remember(
        "Pinecrest compost bay 2 was turned on 2026-11-20", "ledger", 0.7,
        {"source": NEW_SOURCE, "fact_id": "compost", "revision": 1},
    )
    assert len(_disk(path)) == 9
    live_before = list(memory.memory_log)

    result = memory.consolidate(max_memories=3, keep_recent_days=30)

    assert result["action"] == "error"
    assert result["persisted"] is False
    assert result["removed"] == 0
    assert memory.memory_log == live_before
    assert memory.persistence_blocked is True
    assert len(_disk(path)) == 9
    # the live session can still answer from everything it had loaded
    hits = [m["thought"] for m in memory.search_memories("seed swap", limit=3)]
    assert any("second Saturday" in h for h in hits)
    # explicit reload is the documented recovery, after which consolidation works
    memory.load()
    assert memory.persistence_blocked is False
    assert len(memory.memory_log) == 9
    again = memory.consolidate(max_memories=3, keep_recent_days=30)
    assert again["action"] == "consolidated"
    assert again["persisted"] is True
    assert len(_disk(path)) == 3
    assert any("compost bay 2" in m["thought"] for m in _open(path).memory_log)


def test_consolidate_on_blocked_store_is_noop_without_touching_log(ledger):
    path, memory = ledger
    memory.persistence_blocked = True
    memory.last_load_error = "synthetic fence"
    before_log = list(memory.memory_log)
    before_bytes = path.read_bytes()

    result = memory.consolidate(max_memories=3, keep_recent_days=30)

    assert result["action"] == "error"
    assert result["no_op_reason"] == "persistence_blocked"
    assert result["persisted"] is False
    assert result["removed"] == 0
    assert result["error"] == "synthetic fence"
    assert memory.memory_log == before_log
    assert path.read_bytes() == before_bytes


def test_consolidate_on_unreadable_primary_removes_nothing(tmp_path):
    path = tmp_path / "guardian_memory.json"
    path.write_bytes(b"{broken synthetic ledger")
    memory = _open(path)
    assert memory.persistence_blocked

    result = memory.consolidate(max_memories=1, keep_recent_days=30)

    assert result["action_taken"] is False
    assert result["removed"] == 0
    assert path.read_bytes() == b"{broken synthetic ledger"


def test_consolidate_below_threshold_reports_unknown_persistence(ledger):
    path, memory = ledger
    result = memory.consolidate(max_memories=100, keep_recent_days=30)
    assert result["action"] == "no_action_needed"
    assert result["persisted"] is None
    assert len(_disk(path)) == 8


def test_consolidate_legacy_save_returning_none_is_not_reported_as_success(ledger, monkeypatch):
    path, memory = ledger
    monkeypatch.setattr(memory, "_save", lambda: None)
    result = memory.consolidate(max_memories=3, keep_recent_days=30)
    assert result["action"] == "consolidated"
    assert result["persisted"] is None


def test_consolidate_result_keys_are_superset_of_previous_contract(ledger):
    path, memory = ledger
    result = memory.consolidate(max_memories=3, keep_recent_days=30)
    expected = {
        "action", "attempted", "action_taken", "no_op_reason", "original_count", "final_count",
        "removed", "metadata_before", "metadata_after", "faiss_before", "faiss_after",
        "rss_before_mb", "rss_after_mb", "vector_rebuild_status", "vector_rebuild_success",
        "persisted", "error",
    }
    assert expected <= set(result)


# --- cleanup_old_memories ---------------------------------------------------

def test_cleanup_old_memories_tolerates_z_stamp_and_persists(tmp_path):
    path = tmp_path / "guardian_memory.json"
    entries = [_ledger_entry(i, _old_stamp(120 + i), priority=0.1) for i in range(3)]
    entries[1]["time"] = _old_stamp(121, utc_z=True)
    entries.append(_ledger_entry(8, _old_stamp(121), priority=0.9))
    _seed(path, entries)
    memory = _open(path)

    result = memory.cleanup_old_memories(days=90, min_priority=0.3)

    assert result["action"] == "cleaned"
    assert result["removed"] == 3
    assert result["persisted"] is True
    assert [m["metadata"]["row"] for m in memory.memory_log] == [8]
    assert _disk(path) == memory.memory_log


def test_cleanup_old_memories_failed_save_restores_memory(ledger, monkeypatch):
    path, memory = ledger
    before_log = list(memory.memory_log)
    before_bytes = path.read_bytes()
    monkeypatch.setattr(memory, "_save", lambda: (_ for _ in ()).throw(OSError("synthetic")))

    result = memory.cleanup_old_memories(days=30, min_priority=0.5)

    assert result["action"] == "error"
    assert result["persisted"] is False
    assert result["removed"] == 0
    assert memory.memory_log == before_log
    assert path.read_bytes() == before_bytes


def test_cleanup_old_memories_blocked_store_is_noop(ledger):
    path, memory = ledger
    memory.persistence_blocked = True
    before_bytes = path.read_bytes()
    result = memory.cleanup_old_memories(days=30, min_priority=0.5)
    assert result["action"] == "error"
    assert result["no_op_reason"] == "persistence_blocked"
    assert len(memory.memory_log) == 8
    assert path.read_bytes() == before_bytes


# --- normal runtime path: monitoring.SystemMonitor._perform_cleanup ---------

def _monitor(memory):
    monitoring = pytest.importorskip("project_guardian.monitoring")

    class MockGuardian:
        config = {}
        memory = None
        web_reader = None
        proposal_system = None

    guardian = MockGuardian()
    guardian.memory = memory
    return monitoring, monitoring.SystemMonitor(memory, guardian)


def _large_ledger(path, n_old=60):
    entries = [_ledger_entry(i, _old_stamp(100 + i, utc_z=(i % 7 == 0))) for i in range(n_old)]
    _seed(path, entries)
    memory = _open(path)
    memory.remember(
        "Plot 7 row spacing for Pinecrest carrots is 25 cm (corrected)", "ledger", 0.9,
        {"source": NEW_SOURCE, "fact_id": "spacing", "revision": 2, "supersedes": "spacing#1"},
    )
    return memory


def test_monitor_count_threshold_cleanup_consolidates_with_z_stamps(tmp_path):
    path = tmp_path / "guardian_memory.json"
    memory = _large_ledger(path)
    monitoring, monitor = _monitor(memory)

    result = monitor._perform_cleanup(
        memory_threshold=20, reason=monitoring.CLEANUP_REASON_MEMORY_COUNT_THRESHOLD
    )

    assert result["outcome"] == monitoring.CLEANUP_OUTCOME_CONSOLIDATED
    assert result["action_taken"] is True
    assert result["memory_after"] <= 20
    assert len(_disk(path)) == len(memory.memory_log) == result["memory_after"]
    assert _open(path).search_memories("row spacing", limit=1)[0]["metadata"]["supersedes"] == "spacing#1"


def test_monitor_cleanup_with_fenced_writer_does_not_force_trim_live_log(tmp_path):
    path = tmp_path / "guardian_memory.json"
    memory = _large_ledger(path)
    monitoring, monitor = _monitor(memory)
    peer = _open(path)
    peer.remember("Pinecrest compost bay 2 was turned on 2026-11-20", "ledger", 0.7,
                  {"source": NEW_SOURCE, "fact_id": "compost", "revision": 1})
    live_before = list(memory.memory_log)
    disk_before = path.read_bytes()

    result = monitor._perform_cleanup(
        memory_threshold=20, reason=monitoring.CLEANUP_REASON_MEMORY_COUNT_THRESHOLD
    )

    assert result["action_taken"] is False
    assert result["no_op_reason"] == "save_failed"
    assert result["outcome"] == monitoring.CLEANUP_OUTCOME_FAILED
    # neither consolidation nor monitoring's force-trim may truncate the live log
    assert memory.memory_log == live_before
    assert path.read_bytes() == disk_before
    assert memory.persistence_blocked is True
    memory.load()
    assert len(memory.memory_log) == len(live_before) + 1


def test_memory_cleanup_direct_consolidate_matches_core_wrapper(ledger):
    path, memory = ledger
    result = MemoryCleanup(memory).consolidate_memories(max_memories=3, keep_recent_days=30)
    assert result["action"] == "consolidated"
    assert result["persisted"] is True
    assert len(_disk(path)) == 3


# --- consolidate_memories: cap tie-break keeps the newest of a tier ----------
# Fictional example: the Driftwood Harbor Marina slip ledger. Facts share one
# priority (restricted facts are all 0.95), so when the cap bites the ranking
# is decided inside a single tier. A stable sort on priority alone kept the
# OLDEST entries and removed the newest -- today's facts and a correction over
# its own superseded revision were the first to go.

def _slip_entry(index, stamp, priority=0.95):
    return {
        "time": stamp,
        "thought": f"Slip A-{index:04d} is leased to vessel registration DW{index:04d}",
        "category": "restricted_fact",
        "priority": priority,
        "metadata": {"source": "slip-ledger-2026.csv", "slip": index},
    }


def _recent_stamp(days_ago, minute=0):
    moment = (datetime.now() - timedelta(days=days_ago)).replace(microsecond=0, second=0)
    return (moment + timedelta(minutes=minute)).isoformat()


def test_cap_within_equal_priority_tier_drops_oldest_not_newest(tmp_path):
    path = tmp_path / "guardian_memory.json"
    # 12 same-priority facts, all within keep_recent_days, oldest first.
    entries = [_slip_entry(i, _recent_stamp(12 - i)) for i in range(12)]
    _seed(path, entries)
    memory = _open(path)

    result = memory.consolidate(max_memories=8, keep_recent_days=30)

    assert result["action"] == "consolidated"
    assert result["removed"] == 4
    kept = [e["metadata"]["slip"] for e in _disk(path)]
    # the four OLDEST slips (0..3) go; the newest eight stay, in log order
    assert kept == [4, 5, 6, 7, 8, 9, 10, 11]
    assert [e["metadata"]["slip"] for e in memory.memory_log] == kept


def test_cap_keeps_log_in_original_order_not_priority_order(tmp_path):
    path = tmp_path / "guardian_memory.json"
    entries = [
        _slip_entry(0, _recent_stamp(5), priority=0.6),
        _slip_entry(1, _recent_stamp(4), priority=0.95),
        _slip_entry(2, _recent_stamp(3), priority=0.6),
        _slip_entry(3, _recent_stamp(2), priority=0.95),
        _slip_entry(4, _recent_stamp(1), priority=0.6),
    ]
    _seed(path, entries)
    memory = _open(path)

    result = memory.consolidate(max_memories=3, keep_recent_days=30)

    assert result["action"] == "consolidated"
    # both 0.95 facts, then the newest 0.6 -- written back in append order
    assert [e["metadata"]["slip"] for e in _disk(path)] == [1, 3, 4]
    assert _open(path).recall_last(1)[0]["metadata"]["slip"] == 4


def test_cap_still_prefers_higher_priority_over_recency(tmp_path):
    path = tmp_path / "guardian_memory.json"
    entries = [_slip_entry(0, _old_stamp(200), priority=0.8)]  # old source-linked record
    entries += [_slip_entry(i, _recent_stamp(6 - i), priority=0.5) for i in range(1, 7)]
    _seed(path, entries)
    memory = _open(path)

    result = memory.consolidate(max_memories=4, keep_recent_days=30)

    assert result["action"] == "consolidated"
    kept = [e["metadata"]["slip"] for e in _disk(path)]
    assert kept[0] == 0, "old 0.8 record outranks newer 0.5 records"
    assert kept[1:] == [4, 5, 6], "within the 0.5 tier the newest survive"


def test_cap_keeps_correction_over_its_superseded_revision(tmp_path):
    adapter_mod = pytest.importorskip("project_guardian.restricted_runtime_adapter")
    path = tmp_path / "guardian_memory.json"
    # 10 older slip facts at the restricted-fact priority (all recent enough to keep).
    _seed(path, [_slip_entry(i, _recent_stamp(20 - i)) for i in range(10)])
    memory = _open(path)
    headers = {"x-elysia-identity": "harbor-master", "x-elysia-token": "driftwood-token"}
    adapter = adapter_mod.RestrictedRuntimeAdapter(
        [adapter_mod.LocalPrincipal(
            "harbor-master", "driftwood-token",
            frozenset({"facts.save", "facts.correct", "facts.retrieve", "facts.history"}),
        )],
        memory=memory,
    )
    prefix = adapter_mod.API_PREFIX
    saved = adapter.handle("POST", f"{prefix}/facts", headers,
                           {"statement": "Slip B-12 is assigned to the ketch Meridian"})
    assert saved.status == 201
    fact_id = saved.body["fact"]["fact_id"]
    corrected = adapter.handle("POST", f"{prefix}/facts/{fact_id}/corrections", headers,
                               {"statement": "Slip B-12 is assigned to the sloop Windlass"})
    assert corrected.status == 200 and corrected.body["fact"]["revision"] == 2
    assert len(memory.memory_log) == 12

    result = memory.consolidate(max_memories=8, keep_recent_days=30)
    assert result["action"] == "consolidated"
    assert result["removed"] == 4

    # restart: fresh MemoryCore + adapter over the same file
    restarted = _open(path)
    restarted.load()
    adapter2 = adapter_mod.RestrictedRuntimeAdapter(
        [adapter_mod.LocalPrincipal(
            "harbor-master", "driftwood-token", frozenset({"facts.retrieve", "facts.history"}),
        )],
        memory=restarted,
    )
    found = adapter2.handle("POST", f"{prefix}/facts/retrieve", headers, {"query": "slip B-12 assigned"})
    assert found.status == 200
    assert [(m["revision"], m["statement"]) for m in found.body["matches"]] == [
        (2, "Slip B-12 is assigned to the sloop Windlass")
    ]
    history = adapter2.handle("GET", f"{prefix}/facts/{fact_id}/history", headers)
    assert history.status == 200
    assert [r["revision"] for r in history.body["revisions"]] == [1, 2]
    assert history.body["revisions"][0]["previous_statement"] is None
    assert history.body["revisions"][1]["previous_statement"] == "Slip B-12 is assigned to the ketch Meridian"


@pytest.mark.parametrize("bad_priority", ["high", None, float("nan"), [0.9]])
def test_consolidate_tolerates_malformed_priority(tmp_path, bad_priority):
    path = tmp_path / "guardian_memory.json"
    entries = [_slip_entry(i, _old_stamp(100 + i), priority=0.4) for i in range(5)]
    entries[2]["priority"] = bad_priority
    _seed(path, entries)
    memory = _open(path)
    memory.remember("Harbour office opens at 07:30", "restricted_fact", 0.95,
                    {"source": "slip-ledger-2026.csv"})

    result = memory.consolidate(max_memories=2, keep_recent_days=30)

    # previously: TypeError comparing the malformed priority -> action="error"
    assert result["action"] == "consolidated"
    assert result["persisted"] is True
    kept = _disk(path)
    assert len(kept) == 1
    assert kept[0]["thought"] == "Harbour office opens at 07:30"


def test_cap_tie_break_treats_unparseable_time_as_recent(tmp_path):
    path = tmp_path / "guardian_memory.json"
    entries = [_slip_entry(i, _recent_stamp(10 - i)) for i in range(6)]
    entries[0]["time"] = "not-a-date"  # malformed stamp on the oldest-positioned entry
    _seed(path, entries)
    memory = _open(path)

    result = memory.consolidate(max_memories=4, keep_recent_days=30)

    assert result["action"] == "consolidated"
    kept = [e["metadata"]["slip"] for e in _disk(path)]
    # the unparseable stamp is treated as recent (kept), then the three newest
    assert kept == [0, 3, 4, 5]


def test_monitor_pressure_path_keeps_latest_session_writes(tmp_path):
    path = tmp_path / "guardian_memory.json"
    _seed(path, [_slip_entry(i, _recent_stamp(25 - i)) for i in range(40)])
    memory = _open(path)
    memory.remember("Slip B-12 is assigned to the sloop Windlass (corrected)", "restricted_fact",
                    0.95, {"source": "slip-ledger-2026.csv", "fact_id": "b12", "revision": 2})
    monitoring, monitor = _monitor(memory)

    result = monitor._perform_cleanup(
        memory_threshold=10, reason=monitoring.CLEANUP_REASON_SYSTEM_MEMORY_PRESSURE,
        system_memory_percent=0.96, consolidation_threshold=10,
    )

    assert result["outcome"] == monitoring.CLEANUP_OUTCOME_CONSOLIDATED
    # monitoring clamps the pressure trim target (config pressure_emergency_min_count)
    assert result["memory_after"] == result["trim_policy"]["trim_target"] < 41
    restarted = _open(path)
    latest = restarted.recall_last(1)[0]
    assert latest["metadata"].get("fact_id") == "b12"
    assert restarted.search_memories("Windlass", limit=1)[0]["metadata"]["revision"] == 2


# --- consolidate_memories: an imported document is kept or removed whole -------
# Fictional example: the Greywater Mill Historical Society minutes. document_ingestion
# stores one import as receipt rows plus chunk rows that share metadata.source_id,
# all at priority 0.8. A cap that landed inside that run kept the newest rows --
# the "completed" receipt -- and dropped the oldest chunks, so the import still
# reported complete, retrieval returned partial text, and re-importing the same
# file was refused as a duplicate. Chunks without their receipt are never
# retrievable either, so the rows are only useful together.

MILL_SOURCE = "doc_" + "7a" * 32
MILL_OTHER = "doc_" + "3c" * 32


def _document_rows(source_id, chunks, start_days_ago, *, filename="mill-minutes-1998.txt"):
    """Receipt + chunk rows in the order document_ingestion writes them, one second apart."""
    base = (datetime.now() - timedelta(days=start_days_ago)).replace(microsecond=0)
    rows = []

    def stamp(i):
        return (base + timedelta(seconds=i)).isoformat()

    receipt = {"source_id": source_id, "filename": filename, "status": "processing", "attempt": 1,
               "managed_copy": source_id + ".txt"}
    rows.append({"time": stamp(0), "thought": "Document import started", "category": "document_source",
                 "priority": 0.8, "metadata": dict(receipt)})
    for n in range(chunks):
        rows.append({
            "time": stamp(1 + n),
            "thought": f"Minute {n + 1}: the Greywater Mill sluice inspection was assigned (ref GM-{n + 1:03d}).",
            "category": "document_chunk", "priority": 0.8,
            "metadata": {"source_id": source_id, "chunk_id": f"{source_id}:document-v1:{n}",
                         "filename": filename, "page": 1},
        })
    rows.append({"time": stamp(chunks + 1), "thought": "Indexing progress 100%", "category": "document_source",
                 "priority": 0.8, "metadata": dict(receipt, chunks_written=chunks, progress_pct=100)})
    rows.append({"time": stamp(chunks + 2), "thought": "Document chunks persisted and verified",
                 "category": "document_source", "priority": 0.8,
                 "metadata": dict(receipt, status="completed", chunk_count=chunks, chunks_written=chunks,
                                  progress_pct=100, completed_at=stamp(chunks + 2))})
    return rows


def _diagnostic_rows(count, days_ago):
    base = (datetime.now() - timedelta(days=days_ago)).replace(microsecond=0)
    return [{"time": (base + timedelta(seconds=i)).isoformat(),
             "thought": f"[Startup] diagnostic {i}: module registry healthy",
             "category": "system", "priority": 0.9, "metadata": {}} for i in range(count)]


def _rows_for(disk, source_id):
    return [e for e in disk if (e.get("metadata") or {}).get("source_id") == source_id]


def test_cap_inside_a_document_removes_the_whole_document_not_its_oldest_chunks(tmp_path):
    path = tmp_path / "guardian_memory.json"
    doc = _document_rows(MILL_SOURCE, chunks=12, start_days_ago=45)  # 15 rows, outside keep_recent_days
    diags = _diagnostic_rows(8, days_ago=44)  # 0.9 tier outranks the 0.8 document
    _seed(path, doc + diags)
    memory = _open(path)
    memory.remember("Greywater Mill wheel diameter is 4.2 m (surveyed 2026).", "restricted_fact", 0.95,
                    {"kind": "restricted_fact", "fact_id": "fact_0000000000000001", "revision": 1})
    assert len(memory.memory_log) == 24

    result = memory.consolidate(max_memories=17, keep_recent_days=30)  # cap lands mid-document

    assert result["action"] == "consolidated"
    assert result["persisted"] is True
    assert result["documents_removed"] == [MILL_SOURCE]
    disk = _disk(path)
    # previously: 7 removed, the completed receipt and 6 chunks of 12 survived
    assert result["removed"] == 15 and len(disk) == 9
    assert _rows_for(disk, MILL_SOURCE) == [], "no receipt and no chunk of the split document remains"
    assert sum(1 for e in disk if e["category"] == "system") == 8
    assert disk[-1]["metadata"]["fact_id"] == "fact_0000000000000001"
    assert [e["thought"] for e in memory.memory_log] == [e["thought"] for e in disk]


def test_document_that_fits_under_the_cap_is_kept_whole(tmp_path):
    path = tmp_path / "guardian_memory.json"
    doc = _document_rows(MILL_SOURCE, chunks=5, start_days_ago=45)  # 8 rows
    old_notes = [_slip_entry(i, _old_stamp(100 + i), priority=0.75) for i in range(10)]
    _seed(path, old_notes + doc)
    memory = _open(path)

    result = memory.consolidate(max_memories=12, keep_recent_days=30)

    assert result["action"] == "consolidated"
    assert result["documents_removed"] == []
    disk = _disk(path)
    assert len(disk) == 12
    assert len(_rows_for(disk, MILL_SOURCE)) == 8, "all receipt and chunk rows of the document kept"
    # slip i is stamped 100+i days ago, so the newest four of the 0.75 tier are 0..3
    assert [e["metadata"]["slip"] for e in disk if "slip" in e["metadata"]] == [0, 1, 2, 3]


def test_only_the_split_document_is_removed_and_the_newer_one_stays_intact(tmp_path):
    path = tmp_path / "guardian_memory.json"
    older = _document_rows(MILL_SOURCE, chunks=6, start_days_ago=60)  # 9 rows
    newer = _document_rows(MILL_OTHER, chunks=4, start_days_ago=40, filename="mill-accounts-1999.txt")  # 7 rows
    _seed(path, older + newer)
    memory = _open(path)

    result = memory.consolidate(max_memories=10, keep_recent_days=30)  # newer fits, older is split

    assert result["action"] == "consolidated"
    assert result["documents_removed"] == [MILL_SOURCE]
    disk = _disk(path)
    assert _rows_for(disk, MILL_SOURCE) == []
    assert len(_rows_for(disk, MILL_OTHER)) == 7
    assert len(disk) == 7


def test_document_removed_entirely_by_the_cap_is_reported(tmp_path):
    path = tmp_path / "guardian_memory.json"
    doc = _document_rows(MILL_SOURCE, chunks=3, start_days_ago=60)  # 6 rows, oldest tier member
    facts = [_slip_entry(i, _old_stamp(40 + i), priority=0.95) for i in range(4)]
    _seed(path, doc + facts)
    memory = _open(path)

    result = memory.consolidate(max_memories=4, keep_recent_days=30)

    assert result["action"] == "consolidated"
    assert result["removed"] == 6
    assert result["documents_removed"] == [MILL_SOURCE]
    assert _rows_for(_disk(path), MILL_SOURCE) == []


def test_no_cap_consolidation_writes_log_back_in_original_order(tmp_path):
    path = tmp_path / "guardian_memory.json"
    entries = [
        _slip_entry(0, _old_stamp(100), priority=0.9),   # old, high priority -> kept
        _slip_entry(1, _old_stamp(90), priority=0.2),    # old, low -> removed
        _slip_entry(2, _recent_stamp(1), priority=0.2),  # recent -> kept
        _slip_entry(3, _old_stamp(80), priority=0.9),    # old, high -> kept
    ]
    _seed(path, entries)
    memory = _open(path)

    # over the threshold, but recent + high-priority already fit: no cap sort
    result = memory.consolidate(max_memories=3, keep_recent_days=30)

    assert result["action"] == "consolidated" and result["removed"] == 1
    assert result["documents_removed"] == []
    # previously the kept set was written as recent-first then high-priority: [2, 0, 3]
    assert [e["metadata"]["slip"] for e in _disk(path)] == [0, 2, 3]


@pytest.mark.parametrize("metadata", [None, "not-a-dict", {}, {"source_id": ""}, {"source_id": 12}])
def test_document_rows_without_a_usable_source_id_are_ordinary_rows(tmp_path, metadata):
    path = tmp_path / "guardian_memory.json"
    rows = _document_rows(MILL_SOURCE, chunks=3, start_days_ago=45)  # 6 rows, intact unit
    stray = dict(rows[1], metadata=metadata, thought="orphan chunk text", time=_old_stamp(46))
    newer_facts = [_slip_entry(i, _old_stamp(31 + i), priority=0.95) for i in range(3)]
    _seed(path, [stray] + rows + newer_facts)
    memory = _open(path)

    result = memory.consolidate(max_memories=9, keep_recent_days=30)  # drops exactly the stray

    assert result["action"] == "consolidated"
    assert result["removed"] == 1 and result["documents_removed"] == []
    disk = _disk(path)
    assert len(_rows_for(disk, MILL_SOURCE)) == 6
    assert not any(e["thought"] == "orphan chunk text" for e in disk)


def test_failed_save_with_a_split_document_restores_every_row(tmp_path, monkeypatch):
    path = tmp_path / "guardian_memory.json"
    _seed(path, _document_rows(MILL_SOURCE, chunks=12, start_days_ago=45) + _diagnostic_rows(8, days_ago=44))
    memory = _open(path)
    before = path.read_bytes()
    monkeypatch.setattr(memory, "_save", lambda: (_ for _ in ()).throw(RuntimeError("disk full")))

    result = memory.consolidate(max_memories=17, keep_recent_days=30)

    assert result["action"] == "error" and result["no_op_reason"] == "save_failed"
    assert result["removed"] == 0 and result["persisted"] is False
    assert len(memory.memory_log) == 23
    assert path.read_bytes() == before


def test_real_import_survives_consolidation_or_can_be_imported_again(tmp_path):
    """Greywater Mill minutes through the real DocumentLibrary: after a cap lands inside the
    document, the store carries no half-import, retrieval does not claim the text, and the
    same file imports again from the same bytes (its managed original is still preserved)."""
    ingestion = pytest.importorskip("project_guardian.document_ingestion")
    path = tmp_path / "memory" / "guardian_memory.json"
    path.parent.mkdir()
    minutes = "\n".join(
        f"Minute {i}: the Greywater Mill Historical Society resolved item {i} of the 1998 annual meeting; "
        f"the millrace sluice inspection was assigned to the wheelwright committee (ref GM-{i:03d})."
        for i in range(1, 61)
    ).encode("utf-8")
    memory = _open(path)
    library = ingestion.DocumentLibrary(memory)
    receipt = library.import_bytes("mill-minutes-1998.txt", minutes)
    assert receipt["status"] == "completed" and receipt["chunk_count"] >= 10
    original = path.parent / "documents" / receipt["managed_copy"]
    assert original.read_bytes() == minutes
    assert library.search("GM-003", limit=1), "text from the first chunk is retrievable"

    # Age the import past keep_recent_days and put a 0.9 diagnostics tier above it.
    rows = _disk(path)
    base = (datetime.now() - timedelta(days=45)).replace(microsecond=0)
    doc_rows = 0
    for i, row in enumerate(rows):
        if row.get("category") in ("document_source", "document_chunk"):
            row["time"] = (base + timedelta(seconds=i)).isoformat()
            doc_rows += 1
    _seed(path, rows + _diagnostic_rows(8, days_ago=44))
    memory = _open(path)
    cap = len(memory.memory_log) - doc_rows // 2

    result = memory.consolidate(max_memories=cap, keep_recent_days=30)

    assert result["action"] == "consolidated"
    assert result["documents_removed"] == [receipt["source_id"]]
    # restart: the document workflow sees no import at all, not a complete one with holes
    restarted = _open(path)
    library = ingestion.DocumentLibrary(restarted)
    assert library.receipts() == []
    assert library.search("GM-003", limit=1) == []
    assert not any(e.get("category") == "document_chunk" for e in restarted.memory_log)
    assert original.read_bytes() == minutes, "preserved original untouched by consolidation"
    # previously: receipts() still said completed, GM-003's chunk was gone, and
    # import_bytes returned duplicate=True without writing anything
    again = library.import_bytes("mill-minutes-1998.txt", minutes)
    assert again["duplicate"] is False and again["status"] == "completed"
    assert again["chunk_count"] == receipt["chunk_count"]
    final = _open(path)
    assert ingestion.DocumentLibrary(final).search("GM-003", limit=1)[0]["source_id"] == receipt["source_id"]
    assert sum(1 for e in final.memory_log if e.get("category") == "document_chunk") == receipt["chunk_count"]


def test_monitor_pressure_path_never_leaves_a_half_imported_document(tmp_path):
    path = tmp_path / "guardian_memory.json"
    doc = _document_rows(MILL_SOURCE, chunks=30, start_days_ago=45)  # 33 rows
    _seed(path, _diagnostic_rows(20, days_ago=46) + doc)
    memory = _open(path)
    memory.remember("Greywater Mill wheel diameter is 4.2 m (surveyed 2026).", "restricted_fact", 0.95,
                    {"kind": "restricted_fact", "fact_id": "fact_0000000000000001", "revision": 1})
    monitoring, monitor = _monitor(memory)

    result = monitor._perform_cleanup(
        memory_threshold=10, reason=monitoring.CLEANUP_REASON_SYSTEM_MEMORY_PRESSURE,
        system_memory_percent=0.96, consolidation_threshold=10,
    )

    assert result["outcome"] == monitoring.CLEANUP_OUTCOME_CONSOLIDATED
    disk = _disk(path)
    kept_doc = _rows_for(disk, MILL_SOURCE)
    assert kept_doc == [] or len(kept_doc) == 33, "document is whole or gone, never partial"
    assert disk[-1]["metadata"]["fact_id"] == "fact_0000000000000001"


@pytest.mark.parametrize("category", [["legacy"], {"legacy": True}], ids=["list", "object"])
@pytest.mark.parametrize(
    "days_ago,priority,legacy_wins",
    [(2, 0.9, False), (2, 0.95, True), (0, 0.9, True)],
    ids=["older-tie-loses", "higher-priority-wins", "newer-tie-wins"],
)
def test_legacy_nonstring_category_obeys_cap(tmp_path, category, days_ago, priority, legacy_wins):
    path = tmp_path / "guardian_memory.json"
    legacy = _ledger_entry(1, _recent_stamp(days_ago), priority=priority)
    legacy["category"] = category
    ordinary = _ledger_entry(2, _recent_stamp(1), priority=0.9)
    entries = [legacy, ordinary]
    _seed(path, entries)
    memory = _open(path)
    assert not memory.persistence_blocked
    assert memory.memory_log == entries

    result = memory.consolidate(max_memories=1, keep_recent_days=30)

    expected = [legacy if legacy_wins else ordinary]
    assert result["action"] == "consolidated", result
    assert result["action_taken"] is True and result["persisted"] is True
    assert result["original_count"] == 2 and result["final_count"] == 1
    assert result["removed"] == 1 and result["documents_removed"] == []
    assert memory.memory_log == _disk(path) == expected
    reopened = _open(path)
    assert not reopened.persistence_blocked
    assert reopened.memory_log == expected


@pytest.mark.parametrize(
    "category", [["document_chunk"], {"category": "document_source"}],
    ids=["list", "object"],
)
def test_legacy_category_does_not_join_document_unit(tmp_path, category):
    path = tmp_path / "guardian_memory.json"
    doc = _document_rows(MILL_SOURCE, chunks=3, start_days_ago=45)
    legacy = _ledger_entry(1, _old_stamp(60), priority=0.75)
    legacy["category"] = category
    legacy["metadata"]["source_id"] = MILL_SOURCE
    _seed(path, [legacy] + doc)
    memory = _open(path)

    result = memory.consolidate(max_memories=len(doc), keep_recent_days=30)

    assert result["action"] == "consolidated", result
    assert result["persisted"] is True and result["removed"] == 1
    assert result["documents_removed"] == []
    assert memory.memory_log == _disk(path) == doc
    reopened = _open(path)
    assert not reopened.persistence_blocked and reopened.memory_log == doc


@pytest.mark.parametrize("category", [["legacy"], {"legacy": True}], ids=["list", "object"])
def test_legacy_category_failed_save_preserves_rows(tmp_path, category, monkeypatch):
    path = tmp_path / "guardian_memory.json"
    legacy = _ledger_entry(1, _recent_stamp(2), priority=0.9)
    legacy["category"] = category
    ordinary = _ledger_entry(2, _recent_stamp(1), priority=0.9)
    entries = [legacy, ordinary]
    _seed(path, entries)
    memory = _open(path)
    before = path.read_bytes()
    monkeypatch.setattr(memory, "_save", lambda: (_ for _ in ()).throw(RuntimeError("synthetic disk full")))

    result = memory.consolidate(max_memories=1, keep_recent_days=30)

    assert result["action"] == "error" and result["no_op_reason"] == "save_failed"
    assert result["persisted"] is False and result["removed"] == 0
    assert memory.memory_log == entries and path.read_bytes() == before
    reopened = _open(path)
    assert not reopened.persistence_blocked and reopened.memory_log == entries
