"""Memory writes must not repeat their payload in local diagnostics."""
import json
import logging
import re

import pytest

from project_guardian.restricted_runtime_adapter import (
    API_PREFIX, OPERATOR_FACT_PERMISSIONS, LocalPrincipal, RestrictedRuntimeAdapter,
)

from project_guardian.memory import MemoryCore
from project_guardian.elysia_loop_core import TimelineMemory as GuardianTimeline
from project_guardian.timeline_memory import TimelineMemory
from test_control_panel_restricted_runtime import _panel, _auth


def test_save_and_correction_are_private(tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    path = str(tmp_path / "memory.json")
    principal = LocalPrincipal("dashboard-operator", "offline", OPERATOR_FACT_PERMISSIONS)
    headers = {"X-Elysia-Identity": principal.identity, "X-Elysia-Token": principal.token}

    def reopen():
        return RestrictedRuntimeAdapter(principals=[principal], memory_filepath=path)

    adapter = reopen()
    route = API_PREFIX + "/facts"
    old, new = "Canary oak parcel.", "Canary birch parcel."
    saved = adapter.handle("POST", route, headers, {"statement": old})
    assert saved.status == 201
    source = saved.body["fact"]["fact_id"]
    result = adapter.handle("POST", route + f"/{source}/corrections", headers, {"statement": new})
    assert result.status == 200 and result.body["persistence_verified"]
    current, = reopen().current_fact_snapshots(verify_primary=True)
    assert (current["fact_id"], current["revision"], current["statement"]) == (source, 2, new)
    out, err = capsys.readouterr()
    for channel in (out, err, caplog.text):
        assert all(marker not in channel for marker in (old, new, source))


@pytest.mark.parametrize("backend", [None, GuardianTimeline, TimelineMemory],
                         ids=["json-only", "guardian-timeline", "alternate-timeline"])
def test_flask_fact_diagnostics_and_persisted_history(tmp_path, capsys, caplog, backend):
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "memory.json"
    db_path = str(tmp_path / "history.db")

    def reopen():
        timeline = backend(db_path) if backend else None
        core = MemoryCore(str(path), timeline_memory=timeline,
                          enable_timeline_logging=bool(timeline), enable_vector_search=False)
        panel = _panel(core, config={"contained_startup": True, "memory_filepath": str(path)})
        return panel, core, timeline

    def events(timeline):
        if timeline is None:
            return []
        if backend is GuardianTimeline:
            return timeline.query_events()
        return timeline.get_events()

    panel, core, timeline = reopen()
    client = panel.app.test_client()
    headers = _auth(panel)
    route = API_PREFIX + "/facts"
    old, new = "Canary oak parcel.", "Canary birch parcel."
    denied = client.post(route, json={"statement": old})
    assert denied.status_code == 401
    assert not core.dump_all() and not events(timeline)
    saved = client.post(route, headers=headers, json={"statement": old})
    assert saved.status_code == 201
    fact = saved.get_json()["fact"]
    source = fact["fact_id"]
    assert (fact["revision"], fact["statement"]) == (1, old)
    first_events = events(timeline)
    corrected = client.post(route + f"/{source}/corrections", headers=headers,
                            json={"statement": new})
    assert corrected.status_code == 200
    assert corrected.get_json()["persistence_verified"]
    assert corrected.get_json()["fact"]["fact_id"] == source
    history_route = route + f"/{source}/history"
    history = client.get(history_route, headers=headers)
    assert history.status_code == 200
    assert [(r["revision"], r["statement"], r["current"])
            for r in history.get_json()["revisions"]] == [(1, old, False), (2, new, True)]

    before_reopen = events(timeline)
    rows = core.dump_all()
    assert len(rows) == 2
    if backend:
        assert len(first_events) == 1 and len(before_reopen) == 2
        assert before_reopen[1:] == first_events
        assert len({event["id"] for event in before_reopen}) == 2
        for event, row in zip(reversed(before_reopen), rows):
            assert event["event_type"] == f'memory_{row["category"]}'
            assert event["summary"] == f'Memory: {row["thought"][:100]}'
            payload = event["payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            assert payload == {key: row[key] for key in ("thought", "category", "priority", "metadata")}
    reopened_panel, reopened_core, reopened_timeline = reopen()
    assert reopened_core.dump_all() == rows
    assert events(reopened_timeline) == before_reopen
    current, = reopened_panel._restricted_adapter().current_fact_snapshots(verify_primary=True)
    assert (current["fact_id"], current["revision"], current["statement"]) == (source, 2, new)
    replay = reopened_panel.app.test_client().get(history_route, headers=_auth(reopened_panel))
    assert replay.status_code == 200
    assert replay.get_json()["revisions"] == history.get_json()["revisions"]
    out, err = capsys.readouterr()
    for channel in (out, err, caplog.text):
        assert all(marker not in channel for marker in (old, new, source))


def test_timestamp_only_receipt_and_heartbeat_silence(tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "diagnostics.json"
    core = MemoryCore(str(path), enable_vector_search=False, enable_timeline_logging=False)
    capsys.readouterr()
    caplog.clear()
    marker = "Synthetic private payload"
    core.remember(marker)
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1
    assert re.fullmatch(r'\[Guardian Memory\] \d{4}-\d{2}-\d{2}T[0-9:.]+: entry saved', lines[0])
    assert marker not in captured.err and marker not in caplog.text
    assert lines[0] in caplog.text
    heartbeat = "[Heartbeat] Synthetic private heartbeat"
    caplog.clear()
    core.remember(heartbeat, priority=1.0)
    captured = capsys.readouterr()
    assert captured.out == "" and heartbeat not in captured.err and heartbeat not in caplog.text
    assert "entry saved" in caplog.text
    reopened = MemoryCore(str(path), enable_vector_search=False, enable_timeline_logging=False)
    assert [r["thought"] for r in reopened.dump_all()] == [marker, heartbeat]
