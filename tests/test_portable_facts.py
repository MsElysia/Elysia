"""Synthetic snapshots through the contained panel's real local adapter."""
import hashlib
import json

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel, ORIGINAL, CORRECTED
from project_guardian import portable_facts as portable
from project_guardian.restricted_runtime_adapter import SEMANTIC_LINKS_FIELD

FACTS = "/api/restricted/v1/facts"
LABEL = {"concept": "port_city", "aliases": ["harbor city"], "project_id": "atlas"}


@pytest.fixture
def saved(tmp_path, monkeypatch):
    monkeypatch.setattr("socket.socket.connect", lambda *_: pytest.fail("unexpected network"))
    path = tmp_path / "memory.json"
    panel = _panel(_memory(path), config={"contained_startup": True, "disposable_root": str(tmp_path)})
    adapter = panel._restricted_adapter()
    headers = _auth(panel)
    adapter.memory.remember("Private conversation marker", category="conversation", priority=0.95,
                            metadata={"private_value": "credential marker"})
    original = adapter.handle("POST", FACTS, headers, {"statement": ORIGINAL})
    assert original.status == 201
    source = original.body["fact"]["fact_id"]
    result = adapter.handle("POST", FACTS + f"/{source}/corrections", headers, {
        "statement": CORRECTED, SEMANTIC_LINKS_FIELD: [
            dict(LABEL, state="selected_existing"),
            {"concept": "private_candidate", "aliases": ["private guess"], "state": "candidate_proposed"},
        ]})
    assert result.status == 200
    return adapter, headers, source, path


def test_only_current_verified_rows_and_approved_labels_round_trip(saved):
    adapter, headers, source, path = saved
    before = path.read_bytes()
    packet = portable.export_current_facts(adapter)
    reopened = _panel(_memory(path), config={"contained_startup": True, "disposable_root": str(path.parent)})
    assert portable.export_current_facts(reopened._restricted_adapter()) == packet
    assert path.read_bytes() == before
    for private in (ORIGINAL, headers["X-Elysia-Token"], "dashboard-operator", "credential marker",
                    str(path), "Private conversation", "private_candidate", "private guess", "previous_statement"):
        assert private not in packet
    assert json.loads(packet)["schema"] == "elysia.current-facts.v1"
    assert portable.read_current_facts(packet) == [{
        "fact_id": source, "revision": 2, "operation": "correct", "statement": CORRECTED,
        "source_sha256": hashlib.sha256(CORRECTED.encode()).hexdigest(), "labels": [LABEL]}]


def test_fresh_durable_snapshot_does_not_refresh_stale_writer(saved):
    adapter, _, source, path = saved
    old = portable.export_current_facts(adapter)
    other = _panel(_memory(path), config={"contained_startup": True, "disposable_root": str(path.parent)})
    new = "The new city is São Tomé."
    result = other._restricted_adapter().handle("POST", FACTS + f"/{source}/corrections", _auth(other),
                                                {"statement": new})
    assert result.status == 200
    before = path.read_bytes()
    packet = portable.export_current_facts(adapter)
    assert packet != old and CORRECTED not in packet
    fact, = portable.read_current_facts(packet)
    assert (fact["statement"], fact["revision"], fact["labels"]) == (new, 3, [])
    assert adapter.current_fact_snapshots()[0]["statement"] == CORRECTED
    assert path.read_bytes() == before


def test_empty_is_distinct_from_unavailable(saved):
    adapter, _, _, path = saved
    empty = _panel(_memory(path.with_name("empty.json")), config={"contained_startup": True,
                                                                "disposable_root": str(path.parent)})
    assert portable.read_current_facts(portable.export_current_facts(empty._restricted_adapter())) == []
    path.write_bytes(b"invalid primary marker")
    with pytest.raises(ValueError, match="unavailable") as error:
        portable.export_current_facts(adapter)
    assert "marker" not in str(error.value) and path.read_bytes() == b"invalid primary marker"


@pytest.mark.parametrize("patch", [{"revision": True}, {"revision": "2"}, {"revision": 1}, {"actor": None},
                                   {"statement": None}, {"kind": "other"}, {"previous_statement": "wrong"}])
def test_malformed_correction_never_exports_retired_statement(saved, patch):
    adapter, _, _, path = saved
    entries = json.loads(path.read_bytes())
    entries[-1]["metadata"].update(patch)
    path.write_text(json.dumps(entries), encoding="utf-8")
    with pytest.raises(ValueError, match="inconsistent") as error:
        portable.export_current_facts(adapter)
    assert ORIGINAL not in str(error.value) and CORRECTED not in str(error.value)


def test_surviving_correction_after_eviction_drops_stale_label(saved):
    adapter, _, _, path = saved
    correction = json.loads(path.read_bytes())[-1]
    correction["metadata"][SEMANTIC_LINKS_FIELD][0]["revision"] = 1
    path.write_text(json.dumps([correction]), encoding="utf-8")
    packet = portable.export_current_facts(adapter)
    record, = portable.read_current_facts(packet)
    assert record["statement"] == CORRECTED and record["labels"] == []
    assert ORIGINAL not in packet and "port_city" not in packet


@pytest.mark.parametrize("change", [
    lambda data: data.update(schema="unknown"),
    lambda data: data.update(authorization=True),
    lambda data: data["facts"].append(data["facts"][0]),
    lambda data: data["facts"][0].update(revision=True),
    lambda data: data["facts"][0].update(fact_id="malformed"),
    lambda data: data["facts"][0].update(statement=ORIGINAL),
    lambda data: data["facts"][0].update(operation="save"),
    lambda data: data["facts"][0].update(actor="trusted"),
    lambda data: data["facts"][0]["labels"][0].update(state="selected_existing"),
    lambda data: data["facts"][0]["labels"][0].update(aliases=["invalid", "invalid"]),
])
def test_untrusted_packets_fail_even_with_recomputed_outer_checksum(saved, change):
    data = json.loads(portable.export_current_facts(saved[0]))
    change(data)
    data["facts_sha256"] = hashlib.sha256(portable.canonical(data["facts"]).encode()).hexdigest()
    with pytest.raises(ValueError, match="Invalid current-facts"):
        portable.read_current_facts(json.dumps(data))


def test_strict_json_and_caps_no_partial_result(saved, monkeypatch):
    adapter = saved[0]
    packet = portable.export_current_facts(adapter)
    for bad in (None, packet.encode(), "[]", "[" * 1200 + "]" * 1200,
                '{"schema":"earlier",' + packet[1:], packet.replace('"facts":', '"facts":[],"facts":'),
                packet.replace("harbor city", "harbor town")):
        with pytest.raises(ValueError, match="Invalid current-facts"):
            portable.read_current_facts(bad)
    monkeypatch.setattr(portable, "MAX_BYTES", len(packet))
    assert portable.export_current_facts(adapter) == packet
    assert portable.read_current_facts(packet)
    for cap, limit in (("MAX_BYTES", len(packet) - 1), ("MAX_FACTS", 0)):
        with monkeypatch.context() as context:
            context.setattr(portable, cap, limit)
            with pytest.raises(ValueError):
                portable.export_current_facts(adapter)
            with pytest.raises(ValueError):
                portable.read_current_facts(packet)
