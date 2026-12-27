"""Advisory plan review must not initialize or recover persisted storage."""
import json
import shutil
from unittest.mock import MagicMock

import pytest

from project_guardian import local_memory_chat as chat
from project_guardian.composition_outcome_feedback import OutcomeFeedbackStore, resolve_outcome_feedback_root
from test_control_panel_restricted_runtime import _auth, _memory, _panel
from test_conversation_store_containment import snapshot
from test_comparable_outcome_learning import TABLE_CTX, _mk_receipt

GOAL = "Extract fictional quote table records"
CAP = "compose.extract_records"
CONSTRAINTS = ["Exclude freight."]
CONDITION = "Show sources."
MARKER = "synthetic-private-corruption-marker"


@pytest.fixture
def circuit(tmp_path, monkeypatch):
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "fixture-planner:1")
    panel = _panel(_memory(tmp_path / "memory.json"), config={
        "contained_startup": True, "disposable_root": str(tmp_path)})
    client = panel.app.test_client()
    headers = _auth(panel)
    outcome = resolve_outcome_feedback_root(tmp_path) / "store.json"
    index = tmp_path / "conversations" / "index.json"
    backup = outcome.with_suffix(".json.bak")
    wire, sent, rankings, on_reply = [], [], [], []
    real_rank = OutcomeFeedbackStore.rank_capabilities

    def rank(self, *args, **kwargs):
        result = real_rank(self, *args, **kwargs)
        rankings.append((kwargs.get("read_only_history", False), result))
        return result

    monkeypatch.setattr(OutcomeFeedbackStore, "rank_capabilities", rank)

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11434)
            self.sock = self

        def connect(self): pass
        def settimeout(self, seconds): pass
        def close(self): pass

        def request(self, method, path, body=None, headers=None):
            self.path = path
            wire.append(path)
            payload = json.loads(body) if body else {}
            if path == "/api/tags":
                value = {"models": [{"name": "fixture-planner:1"}, {"name": "fixture-checker:2"}]}
            elif path == "/api/show":
                value = {"model_info": {"general.architecture": "fixture"}}
            else:
                assert path == "/api/chat"
                sent.append(payload)
                answers = [{"objective": GOAL, "steps": [{"capability": CAP,
                            "expected_outcome": "Extract fixture records"}]},
                           {"decision": "check", "step": 1, "reason": "missing_input"},
                           {"decision": "check", "operation": "find evidence", "check": "source_match"}]
                value = {"model": payload["model"], "done": True, "done_reason": "stop",
                         "message": {"content": json.dumps(answers[len(sent) - 1])}}
            self.response = MagicMock()
            self.response.status = 200
            self.response.read.return_value = json.dumps(value).encode()

        def getresponse(self):
            if self.path == "/api/chat" and on_reply:
                on_reply[0](len(sent))
            return self.response

    monkeypatch.setattr(chat.http.client, "HTTPConnection", Connection)

    def seed(bound, *, recovery=None):
        cid = None
        if bound:
            created = client.post("/api/conversations", headers=headers, json={
                "objective": GOAL, "constraints": CONSTRAINTS, "completion_condition": CONDITION})
            assert created.status_code == 201
            cid = created.get_json()["conversation_id"]
        store = panel._conversation_store()
        store.create(objective="Unrelated synthetic conversation")
        # Existing writer for valid, comparable, independent synthetic host observations.
        for i in range(12):
            receipt = _mk_receipt(i + 1, CAP)
            if recovery is not None:
                receipt["outcome"]["recovery"] = recovery
            store.outcome_store.ingest_receipt(receipt,
                conversation_id=f"conv_{i+1:016x}", strategy_context=TABLE_CTX,
                evaluation={"met": True})
        assert store.outcome_store.stats_for(CAP, strategy_context=TABLE_CTX,
            read_only_history=True)["evidence_sufficient"]
        if bound:
            assert store.write_checkpoint(cid, reason="operator")["revision"] == 1
        return cid

    def damage(kind):
        if kind == "missing_index":
            index.unlink()
        elif kind in ("missing_outcome", "missing_both"):
            shutil.rmtree(outcome.parent)
            if kind == "missing_both":
                index.unlink()
        elif kind == "missing_primary":
            assert backup.exists()
            outcome.unlink()
        elif kind in ("corrupt", "corrupt_backup"):
            if kind == "corrupt":
                backup.unlink()
            else:
                assert backup.exists()
            outcome.write_text("{" + MARKER, encoding="utf-8")
        elif kind == "schema":
            outcome.write_text(json.dumps({"schema": MARKER, "entries": []}), encoding="utf-8")
        elif kind == "invalid_utf8":
            outcome.write_bytes(b"\xff\xfe" + MARKER.encode())
        elif kind == "nested":
            outcome.write_text("[" * 2000 + "0" + "]" * 2000, encoding="utf-8")
        elif kind == "entries":
            outcome.write_text(json.dumps({"schema": json.loads(outcome.read_bytes())["schema"],
                                          "entries": MARKER}), encoding="utf-8")
        elif kind == "unsafe_index":
            index.unlink()
            index.mkdir()
        elif kind == "unsafe_outcome":
            outcome.unlink()
            outcome.mkdir()
        elif kind != "healthy":
            raise AssertionError(kind)

    def ask(mode, cid=None, *, revision=1, auth=True, extra=None):
        options = {"preview": {"preview_review_prompts": True},
                   "review": {"run_local_reviews": True, "checker_model": "fixture-checker:2"},
                   "ordinary": {"run_local_reviews": False, "preview_review_prompts": False}}[mode]
        body = {"goal": GOAL, "constraints": CONSTRAINTS, "strategy_context": TABLE_CTX, **options}
        if cid is not None:
            body.update(conversation_id=cid, expected_revision=revision, completion_condition=CONDITION)
        return client.post("/api/composition/propose", headers=headers if auth else {},
                           json={**body, **(extra or {})})

    return seed, damage, ask, wire, sent, rankings, on_reply, lambda: snapshot(tmp_path), outcome


def check_success(response, mode, sent, rankings, *, available, measured):
    data = response.get_json()
    assert response.status_code == 200, data
    assert data["authorization_granted"] is False
    assert data["planner_calls"] == 1
    assert data["review_calls"] == (2 if mode == "review" else 0)
    assert len(sent) == (3 if mode == "review" else 1)
    assert data["review_previews"]
    assert len(rankings) == 2
    for read_only, rows in rankings:
        assert read_only
        row = next(row for row in rows if row["capability"] == CAP)
        assert row["stats"]["history_available"] is available
        assert row["reliability"] == ("measured" if measured else "unknown")
        assert row["recommendation_basis"] == ("measured_history" if measured else "current_suitability")
        assert row["authorization_granted"] is False
    assert MARKER not in json.dumps(data) + json.dumps(sent)


@pytest.mark.parametrize("mode", ["preview", "review"])
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("kind", ["healthy", "missing_index", "missing_outcome", "missing_primary",
                                   "corrupt", "corrupt_backup", "schema", "entries",
                                   "missing_both", "invalid_utf8", "nested"])
def test_advisory_read_preserves_storage(circuit, mode, bound, kind):
    seed, damage, ask, wire, sent, rankings, _, footprint, _ = circuit
    cid = seed(bound)
    damage(kind)
    before = footprint()
    response = ask(mode, cid)
    after = footprint()
    print(f"{mode} bound={bound} {kind}: HTTP {response.status_code} changed={before != after} "
          f"ranks={[(flag, [r['reliability'] for r in rows if r['capability'] == CAP]) for flag, rows in rankings]}")
    assert before == after
    healthy = kind in ("healthy", "missing_index")
    check_success(response, mode, sent, rankings, available=healthy, measured=healthy)
    if bound and kind in ("healthy", "missing_both", "corrupt_backup"):
        wire.clear(); sent.clear(); rankings.clear()
        check_success(ask(mode, cid), mode, sent, rankings, available=healthy, measured=healthy)
        assert before == footprint()


@pytest.mark.parametrize("mode", ["preview", "review"])
@pytest.mark.parametrize("bound", [False, True])
def test_fresh_storage_stays_absent(circuit, mode, bound):
    _, _, ask, wire, sent, rankings, _, footprint, _ = circuit
    before = footprint()
    response = ask(mode, "conv_aaaaaaaaaaaaaaaa" if bound else None)
    print(f"{mode} fresh bound={bound}: HTTP {response.status_code} changed={before != footprint()}")
    assert before == footprint()
    if bound:
        assert response.status_code == 409
        assert response.get_json()["error"] == "plan_task_state_stale"
        assert not wire and not rankings
    else:
        check_success(response, mode, sent, rankings, available=False, measured=False)


@pytest.mark.parametrize("mode", ["preview", "review"])
@pytest.mark.parametrize("kind", ["stale", "unsafe_index", "unsafe_outcome", "denied", "invalid"])
def test_refusal_never_initializes(circuit, mode, kind):
    seed, damage, ask, wire, sent, rankings, _, footprint, _ = circuit
    cid = seed(True)
    if kind.startswith("unsafe"):
        damage(kind)
    else:
        damage("missing_outcome")
    before = footprint()
    response = ask(mode, cid, revision=0 if kind == "stale" else 1,
                   auth=kind != "denied", extra={"checker_model": False} if kind == "invalid" else None)
    assert response.status_code in (400, 401, 403, 409), response.get_json()
    assert not wire and not rankings
    assert before == footprint()
    assert MARKER not in response.get_data(as_text=True)


@pytest.mark.parametrize("mode", ["preview", "review"])
def test_late_outcome_corruption_is_not_recovered(circuit, mode):
    seed, damage, ask, wire, sent, rankings, on_reply, footprint, _ = circuit
    cid = seed(True)
    changed = []
    def edit(n):
        if n == 1:
            damage("corrupt_backup")
            changed.append(footprint())
    on_reply.append(edit)
    response = ask(mode, cid)
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["authorization_granted"] is False
    assert len(sent) == (3 if mode == "review" else 1)
    assert len(rankings) == 2 and all(flag for flag, _ in rankings)
    assert next(r for r in rankings[0][1] if r["capability"] == CAP)["reliability"] == "measured"
    row = next(r for r in rankings[1][1] if r["capability"] == CAP)
    assert row["reliability"] == "unknown" and row["stats"]["history_available"] is False
    assert changed == [footprint()]
    assert MARKER not in response.get_data(as_text=True) + json.dumps(sent)


@pytest.mark.parametrize("kind", ["fresh", "corrupt", "corrupt_backup", "schema"])
def test_explicit_opt_out_retains_existing_initialization_and_recovery(circuit, kind):
    seed, damage, ask, wire, sent, rankings, _, footprint, _ = circuit
    if kind != "fresh":
        seed(False)
        damage(kind)
    before = footprint()
    response = ask("ordinary")
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["authorization_granted"] is False
    assert len(sent) == 1
    assert len(rankings) == 2 and not any(flag for flag, _ in rankings)
    assert before != footprint()

@pytest.mark.parametrize("mode", ["preview", "review"])
def test_late_bound_state_change_refuses_without_restoring_outcomes(circuit, mode):
    seed, damage, ask, wire, sent, rankings, on_reply, footprint, outcome = circuit
    cid = seed(True)
    changed = []
    def edit(n):
        if n == 1:
            damage("corrupt_backup")
            path = outcome.parents[2] / "conversations" / cid / "conversation.json"
            state = json.loads(path.read_bytes())
            state["completion_condition"] = "Changed fixture condition."
            path.write_text(json.dumps(state), encoding="utf-8")
            changed.append(footprint())
    on_reply.append(edit)
    response = ask(mode, cid)
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["error"] == "plan_task_state_stale"
    assert response.get_json()["planner_calls"] == 1
    assert response.get_json()["review_calls"] == 0
    assert response.get_json()["authorization_granted"] is False
    assert len(sent) == 1 and len(rankings) == 1
    assert changed == [footprint()]


@pytest.mark.parametrize("mode", ["preview", "review"])
@pytest.mark.parametrize("kind", ["unsafe_index", "unsafe_outcome"])
def test_unbound_unsafe_paths_refuse_before_catalog(circuit, mode, kind):
    seed, damage, ask, wire, sent, rankings, _, footprint, _ = circuit
    seed(False)
    damage(kind)
    before = footprint()
    response = ask(mode)
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["error"] == "plan_task_state_stale"
    assert not wire and not rankings
    assert before == footprint()


def test_authenticated_plan_explanation_excludes_overlong_writer_rows(circuit):
    seed, damage, ask, wire, sent, rankings, _, footprint, outcome = circuit
    cid = seed(True, recovery="界" * 80)
    before = footprint()
    check_success(ask("preview", cid), "preview", sent, rankings,
                  available=True, measured=True)
    assert footprint() == before
    wire.clear(); sent.clear(); rankings.clear()
    raw = json.loads(outcome.read_bytes())
    # Three distinct genuine writer rows would otherwise be enough to
    # promote nine valid observations to measured history.
    for row in raw["entries"][:3]:
        assert row["recovery"] == "界" * 80
        row["recovery"] += "界"
    outcome.write_text(json.dumps(raw), encoding="utf-8")
    before = footprint()
    stamps = {p: p.stat().st_mtime_ns for p in outcome.parent.iterdir() if p.is_file()}
    response = ask("preview", cid)
    assert footprint() == before
    assert stamps == {p: p.stat().st_mtime_ns for p in outcome.parent.iterdir() if p.is_file()}
    check_success(response, "preview", sent, rankings, available=True, measured=False)
    for _, rows in rankings:
        row = next(row for row in rows if row["capability"] == CAP)
        assert row["stats"]["sample_size"] == 9
        assert row["stats"]["excluded_damaged_entries"] == 3
        assert row["history_bonus"] == 0


@pytest.mark.parametrize("mode", ["ordinary", "preview"])
def test_authenticated_plan_excludes_explicit_contradictory_feedback(circuit, mode):
    seed, _, ask, wire, sent, rankings, _, footprint, outcome = circuit
    cid = seed(True)

    def score(samples, measured):
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns)
                  for p in outcome.parent.iterdir() if p.is_file()}
        full_before = footprint()
        response = ask(mode, cid)
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["authorization_granted"] is False
        assert len(sent) == 1 and len(rankings) == 2
        for read_only, rows in rankings:
            assert read_only is (mode == "preview")
            row = next(row for row in rows if row["capability"] == CAP)
            print(f"{mode}: samples={row['stats']['sample_size']} reliability={row['reliability']} "
                  f"bonus={row['history_bonus']}")
            assert row["stats"]["sample_size"] == samples
            assert row["reliability"] == ("measured" if measured else "unknown")
            assert row["recommendation_basis"] == ("measured_history" if measured else "current_suitability")
            assert bool(row["history_bonus"]) is measured and not row["authorization_granted"]
        assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns)
                          for p in outcome.parent.iterdir() if p.is_file()}
        if mode == "preview":
            assert full_before == footprint()
        wire.clear(); sent.clear(); rankings.clear()

    score(12, True)
    raw = json.loads(outcome.read_bytes())
    raw["entries"][0]["verification_status"] = "failed"
    raw["entries"][1]["strategy_context"]["completion_condition_met"] = False
    raw["entries"][2]["counts_toward_reliability"] = 1
    outcome.write_text(json.dumps(raw), encoding="utf-8")
    score(9, False)
