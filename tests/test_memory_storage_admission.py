"""MemoryCore durable admission against stable redirected synthetic storage."""
import os

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel, ORIGINAL, CORRECTED, OTHER_WORDING


def _link(path, target, *, directory=False, hard=False):
    try:
        if hard:
            os.link(target, path)
        else:
            path.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"link fixture unavailable: {exc}")


def _files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


def test_authenticated_fact_creation_refuses_redirected_parent(tmp_path):
    root = tmp_path / "configured"
    directory = root / "memory"
    path = directory / "guardian_memory.json"
    outside = tmp_path / "separate"
    memory = _memory(path)
    panel = _panel(memory, config={"contained_startup": True,
                                   "memory_filepath": str(path)})
    client = panel.app.test_client()
    directory.rename(outside)
    (outside / "unrelated.txt").write_text("synthetic sentinel")
    _link(directory, outside, directory=True)
    before = _files(outside)
    assert client.post("/api/restricted/v1/facts", json={"statement": ORIGINAL}).status_code == 401
    response = client.post("/api/restricted/v1/facts", headers=_auth(panel),
                           json={"statement": ORIGINAL})
    assert response.status_code >= 400
    assert _files(outside) == before
    assert memory.memory_log == []


@pytest.mark.parametrize("target", ["primary", "lock"])
@pytest.mark.parametrize("hard", [False, True])
def test_existing_unsafe_leaf_refused_before_sidecar_creation(tmp_path, target, hard):
    directory = tmp_path / "memory"
    directory.mkdir()
    path = directory / "guardian_memory.json"
    outside = tmp_path / "separate.json"
    outside.write_text("[]")
    lock = path.with_name(path.name + ".memorycore.lock")
    _link(path if target == "primary" else lock, outside, hard=hard)
    before = outside.read_bytes()
    memory = _memory(path)
    assert memory.persistence_blocked
    with pytest.raises(RuntimeError):
        memory.verified_primary_snapshot()
    with pytest.raises(RuntimeError):
        memory.restore_records([{"thought": "synthetic replacement"}])
    assert outside.read_bytes() == before
    if target == "primary":
        assert not lock.exists()
    else:
        assert not path.exists()


@pytest.mark.parametrize("operation", ["read", "restore", "forget", "remember", "reload"])
def test_loaded_history_refuses_redirected_ancestor(tmp_path, operation):
    directory = tmp_path / "configured" / "memory"
    path = directory / "guardian_memory.json"
    memory = _memory(path)
    memory.remember("ordinary synthetic original", priority=0.9)
    outside = tmp_path / "separate"
    directory.parent.rename(outside)
    _link(directory.parent, outside, directory=True)
    before = _files(outside)
    if operation == "reload":
        memory.load()
        assert memory.persistence_blocked
    else:
        actions = {
            "read": memory.verified_primary_snapshot,
            "restore": lambda: memory.restore_records([{"thought": "replacement"}]),
            "forget": memory.forget,
            "remember": lambda: memory.remember("synthetic new record", priority=0.9),
        }
        with pytest.raises(RuntimeError):
            actions[operation]()
    assert _files(outside) == before


def test_ordinary_fact_correction_reopen(tmp_path):
    path = tmp_path / "configured" / "memory" / "guardian_memory.json"
    panel = _panel(_memory(path), config={"contained_startup": True,
                                          "memory_filepath": str(path)})
    client = panel.app.test_client()
    created = client.post("/api/restricted/v1/facts", headers=_auth(panel),
                          json={"statement": ORIGINAL})
    assert created.status_code == 201
    fact_id = created.get_json()["fact"]["fact_id"]
    corrected = client.post(f"/api/restricted/v1/facts/{fact_id}/corrections",
                            headers=_auth(panel), json={"statement": CORRECTED})
    assert corrected.status_code == 200
    reopened = _panel(_memory(path), config={"contained_startup": True,
                                             "memory_filepath": str(path)})
    result = reopened.app.test_client().post("/api/restricted/v1/facts/retrieve",
                                             headers=_auth(reopened),
                                             json={"query": OTHER_WORDING})
    assert result.status_code == 200
    assert [(r["revision"], r["statement"]) for r in result.get_json()["matches"]] == [(2, CORRECTED)]


def test_relative_configuration_preserves_lexical_admission(tmp_path):
    from project_guardian.memory_paths import resolve_memory_paths

    configured = tmp_path / "configured"
    configured.mkdir()
    outside = tmp_path / "separate"
    outside.mkdir()
    (outside / "sentinel.txt").write_text("synthetic sentinel")
    _link(configured / "memory", outside, directory=True)
    before = _files(outside)
    result = resolve_memory_paths({"memory_filepath": "memory/guardian_memory.json"},
                                  configured)
    assert result["memory_filepath"] == str(configured / "memory" / "guardian_memory.json")
    memory = _memory(result["memory_filepath"])
    assert memory.persistence_blocked
    assert _files(outside) == before
