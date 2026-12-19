"""Contained lazy store admission, actual Flask routes, synthetic filesystem only."""
from pathlib import Path
import os

import pytest

from project_guardian.contained_startup import build_contained_startup_config
from test_control_panel_restricted_runtime import _auth, _memory, _panel


def snapshot(root):
    """Do not traverse redirected directories; compare names and bytes."""
    result = {}
    def visit(directory):
        for p in sorted(directory.iterdir()):
            rel = str(p.relative_to(root))
            if p.is_symlink():
                result[rel] = ("link", os.readlink(p))
            elif p.is_dir():
                result[rel] = ("dir",)
                visit(p)
            else:
                result[rel] = ("file", p.read_bytes())
    visit(root)
    return result


def link(path, target, *, directory=False, hard=False):
    try:
        if hard:
            os.link(target, path)
        else:
            path.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"synthetic link not supported: {type(exc).__name__}")


@pytest.mark.parametrize("unsafe", [
    "conversation_root", "index", "index_tmp", "outcome_root", "outcome_primary",
    "outcome_tmp", "outcome_backup", "record_dir", "record", "checkpoint", "archive",
    "hardlink_tmp", "disposable_root", "data_root",
])
def test_lazy_store_rejects_unsafe_path_without_partial_writes(tmp_path, unsafe):
    root = tmp_path / "contained"
    sibling = tmp_path / "unrelated"
    sibling.mkdir()
    sentinel = sibling / "sentinel.json"
    sentinel.write_text("synthetic sentinel only", encoding="utf-8")
    config = build_contained_startup_config(root)
    conv = root / "conversations"
    outcome = root / "data" / "composition_outcome_feedback"
    if unsafe == "disposable_root":
        alias = tmp_path / "alias"
        link(alias, root, directory=True)
        config["disposable_root"] = str(alias)
    elif unsafe == "conversation_root":
        link(conv, sibling, directory=True)
    elif unsafe == "data_root":
        (root / "data").rmdir()
        link(root / "data", sibling, directory=True)
    elif unsafe == "outcome_root":
        link(outcome, sibling, directory=True)
    elif unsafe.startswith("outcome_"):
        outcome.mkdir()
        name = {"outcome_primary": "store.json", "outcome_tmp": "store.json.tmp",
                "outcome_backup": "store.json.bak"}[unsafe]
        link(outcome / name, sentinel)
    else:
        conv.mkdir()
        if unsafe == "index":
            link(conv / "index.json", sentinel)
        elif unsafe in ("index_tmp", "hardlink_tmp"):
            link(conv / "index.json.tmp", sentinel, hard=unsafe == "hardlink_tmp")
        else:
            record = conv / "conv_0123456789abcdef"
            if unsafe == "record_dir":
                link(record, sibling, directory=True)
            else:
                record.mkdir()
                name = {"record": "conversation.json", "checkpoint": "checkpoint.json",
                        "archive": "messages_archive.jsonl"}[unsafe]
                link(record / name, sentinel)
    panel = _panel(_memory(Path(config["memory_filepath"])), config=config)
    before = snapshot(tmp_path)
    client = panel.app.test_client()
    denied = client.post("/api/conversations", json={"objective": "Synthetic test"})
    assert denied.status_code in (401, 403)
    assert snapshot(tmp_path) == before
    result = client.post("/api/conversations", headers=_auth(panel),
                         json={"objective": "Synthetic test"})
    assert result.status_code in (400, 503), result.get_json()
    assert result.get_json()["success"] is False
    assert snapshot(tmp_path) == before
    assert sentinel.read_text(encoding="utf-8") == "synthetic sentinel only"


def test_ordinary_lazy_create_and_reopen(tmp_path):
    root = tmp_path / "contained"
    config = build_contained_startup_config(root)
    def reopen():
        return _panel(_memory(Path(config["memory_filepath"])), config=config)
    panel = reopen()
    assert not (root / "conversations").exists()
    created = panel.app.test_client().post("/api/conversations", headers=_auth(panel),
        json={"objective": "Fictional task", "constraints": ["Do not execute."]})
    assert created.status_code == 201, created.get_json()
    cid = created.get_json()["conversation_id"]
    panel = reopen()
    loaded = panel.app.test_client().get(f"/api/conversations/{cid}", headers=_auth(panel))
    assert loaded.status_code == 200, loaded.get_json()
    assert loaded.get_json()["conversation"]["constraints"] == ["Do not execute."]
    assert (root / "conversations" / "index.json").is_file()
    assert (root / "conversations" / cid / "conversation.json").is_file()
    assert (root / "data" / "composition_outcome_feedback" / "store.json").is_file()


@pytest.mark.parametrize("late", ["index_tmp", "outcome_tmp", "record_tmp"])
def test_open_store_rechecks_storage_before_record_write(tmp_path, late):
    from project_guardian.conversation_continuity import (
        ConversationStore, ContinuityError, resolve_conversation_root,
    )
    root = tmp_path / "contained"
    config = build_contained_startup_config(root)
    store = ConversationStore(resolve_conversation_root(config["disposable_root"]))
    cid = store.create(objective="Fictional task")["conversation_id"]
    sentinel = tmp_path / "sentinel.json"
    sentinel.write_text("unchanged synthetic text", encoding="utf-8")
    path = {
        "index_tmp": root / "conversations" / "index.json.tmp",
        "outcome_tmp": root / "data" / "composition_outcome_feedback" / "store.json.tmp",
        "record_tmp": root / "conversations" / cid / "conversation.json.tmp",
    }[late]
    link(path, sentinel)
    before = snapshot(tmp_path)
    with pytest.raises(ContinuityError):
        store.append_message(cid, role="user", content="Synthetic note")
    assert snapshot(tmp_path) == before


def test_open_outcome_store_rechecks_backup_before_write(tmp_path):
    from project_guardian.composition_outcome_feedback import OutcomeFeedbackError, OutcomeFeedbackStore
    root = tmp_path / "feedback"
    store = OutcomeFeedbackStore(root)
    sentinel = tmp_path / "sentinel.json"
    sentinel.write_text("unchanged synthetic text", encoding="utf-8")
    link(root / "store.json.bak", sentinel)
    before = snapshot(tmp_path)
    with pytest.raises(OutcomeFeedbackError):
        store._write_store(store._empty_store())
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("inspection_failure", [False, True])
def test_lazy_reparse_or_uninspectable_component_refused(tmp_path, monkeypatch, inspection_failure):
    root = tmp_path / "contained"
    config = build_contained_startup_config(root)
    target = root / "conversations"
    target.mkdir()
    panel = _panel(_memory(Path(config["memory_filepath"])), config=config)
    before = snapshot(tmp_path)
    original = Path.lstat
    def inspect(path, *args, **kwargs):
        attrs = original(path, *args, **kwargs)
        if path == target:
            if inspection_failure:
                raise PermissionError("synthetic inspection failure")
            class Reparse:
                st_mode = attrs.st_mode
                st_file_attributes = 0x400
            return Reparse()
        return attrs
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", inspect)
        result = panel.app.test_client().post("/api/conversations", headers=_auth(panel),
                                              json={"objective": "Fictional task"})
    assert result.status_code in (400, 503), result.get_json()
    assert result.get_json()["success"] is False
    assert snapshot(tmp_path) == before


def test_resolution_does_not_initialize_missing_root(tmp_path):
    from project_guardian.conversation_continuity import ConversationStore, resolve_conversation_root
    root = tmp_path / "missing"
    path = resolve_conversation_root(root)
    assert path == root / "conversations"
    assert not root.exists()
    store = ConversationStore(path)
    assert store.create(objective="Fictional task")["objective"] == "Fictional task"
