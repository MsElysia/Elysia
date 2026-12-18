"""Completed duplicate imports must revalidate their preserved original bytes."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from project_guardian.document_ingestion import DocumentLibrary, ImportFailure
from project_guardian.memory import MemoryCore


RAW = b"The synthetic beacon is stored at Cedar Pier."


def _memory(path: Path) -> MemoryCore:
    return MemoryCore(
        filepath=str(path),
        enable_timeline_logging=False,
        enable_vector_search=False,
    )


def _library(tmp_path: Path) -> DocumentLibrary:
    return DocumentLibrary(_memory(tmp_path / "memory.json"))


def _snapshot(library: DocumentLibrary):
    return (
        copy.deepcopy(library.memory.memory_log),
        Path(library.memory.filepath).read_bytes(),
    )


def _assert_unchanged(library: DocumentLibrary, before) -> None:
    assert library.memory.memory_log == before[0]
    assert Path(library.memory.filepath).read_bytes() == before[1]


@pytest.mark.parametrize("mutation", ["missing", "same_length", "oversized"])
def test_completed_duplicate_rejects_missing_or_changed_original_without_writes(
    tmp_path, mutation
):
    library = _library(tmp_path)
    receipt = library.import_bytes("beacon.txt", RAW)
    original = library.root / receipt["managed_copy"]
    before = _snapshot(library)
    if mutation == "missing":
        original.unlink()
    elif mutation == "same_length":
        original.write_bytes(b"X" * len(RAW))
    else:
        original.write_bytes(RAW + b"!")

    with pytest.raises(ImportFailure, match="original|source|recovery|changed"):
        library.import_bytes("renamed.txt", RAW)

    _assert_unchanged(library, before)


def test_intact_duplicate_after_restart_uses_one_bounded_read_and_writes_nothing(
    tmp_path, monkeypatch
):
    first = _library(tmp_path)
    receipt = first.import_bytes("beacon.txt", RAW)
    restored = DocumentLibrary(_memory(Path(first.memory.filepath)))
    original_path = restored.root / receipt["managed_copy"]
    before = _snapshot(restored)
    reads = []
    real_open = Path.open

    class ReadSpy:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def read(self, size=-1):
            reads.append(size)
            return self.handle.read(size)

        def __getattr__(self, name):
            return getattr(self.handle, name)

    def open_spy(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if path == original_path and mode == "rb":
            return ReadSpy(handle)
        return handle

    monkeypatch.setattr(Path, "open", open_spy)
    duplicate = restored.import_bytes("same-content.md", RAW)

    assert duplicate["duplicate"] is True
    assert duplicate["source_id"] == receipt["source_id"]
    assert reads == [len(RAW) + 1]
    _assert_unchanged(restored, before)


def test_completed_duplicate_rejects_unsafe_managed_name_without_writes(tmp_path):
    library = _library(tmp_path)
    library.import_bytes("beacon.txt", RAW)
    latest = next(
        entry for entry in reversed(library.memory.memory_log)
        if entry.get("category") == "document_source"
    )
    latest["metadata"]["managed_copy"] = "../outside.txt"
    Path(library.memory.filepath).write_text(
        json.dumps(library.memory.memory_log, indent=2), encoding="utf-8"
    )
    before = _snapshot(library)

    with pytest.raises(ImportFailure, match="original|path|recovery|unsafe"):
        library.import_bytes("beacon.txt", RAW)

    _assert_unchanged(library, before)


def test_completed_duplicate_rejects_symlinked_original_without_touching_target(
    tmp_path,
):
    library = _library(tmp_path)
    receipt = library.import_bytes("beacon.txt", RAW)
    original = library.root / receipt["managed_copy"]
    sentinel = tmp_path / "outside.txt"
    sentinel.write_bytes(RAW)
    original.unlink()
    try:
        original.symlink_to(sentinel)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    before = _snapshot(library)

    with pytest.raises(ImportFailure, match="symlink|reparse"):
        library.import_bytes("beacon.txt", RAW)

    assert sentinel.read_bytes() == RAW
    _assert_unchanged(library, before)


@pytest.mark.parametrize("inspection", ["stat", "lstat"])
def test_completed_duplicate_normalizes_physical_inspection_errors_without_writes(
    tmp_path, monkeypatch, inspection
):
    library = _library(tmp_path)
    receipt = library.import_bytes("beacon.txt", RAW)
    original = library.root / receipt["managed_copy"]
    before = _snapshot(library)
    real_inspection = getattr(Path, inspection)

    def deny(path, *args, **kwargs):
        if path == original:
            raise PermissionError(f"synthetic {inspection} failure")
        return real_inspection(path, *args, **kwargs)

    monkeypatch.setattr(Path, inspection, deny)

    with pytest.raises(ImportFailure, match="unavailable|recovery"):
        library.import_bytes("renamed.md", RAW)

    _assert_unchanged(library, before)


def test_completed_duplicate_rejects_growth_after_inspection_with_bounded_read(
    tmp_path, monkeypatch
):
    library = _library(tmp_path)
    receipt = library.import_bytes("beacon.txt", RAW)
    original = library.root / receipt["managed_copy"]
    before = _snapshot(library)
    reads = []
    real_open = Path.open

    class ReadSpy:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def read(self, size=-1):
            reads.append(size)
            return self.handle.read(size)

        def __getattr__(self, name):
            return getattr(self.handle, name)

    def grow_before_read(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if path == original and mode == "rb":
            with real_open(path, "ab") as writer:
                writer.write(b"!")
            return ReadSpy(handle)
        return handle

    monkeypatch.setattr(Path, "open", grow_before_read)

    with pytest.raises(ImportFailure, match="missing|changed|recovery"):
        library.import_bytes("renamed.md", RAW)

    assert reads == [len(RAW) + 1]
    _assert_unchanged(library, before)


def test_interrupted_import_retry_behavior_is_unchanged(tmp_path, monkeypatch):
    library = _library(tmp_path)
    original_save = library._save
    failed = False

    def fail_completion(category, text, meta):
        nonlocal failed
        if category == "document_source" and meta["status"] == "completed" and not failed:
            failed = True
            raise OSError("synthetic completion failure")
        original_save(category, text, meta)

    monkeypatch.setattr(library, "_save", fail_completion)
    with pytest.raises(ImportFailure):
        library.import_bytes("beacon.txt", RAW)
    receipt = library.import_bytes("beacon.txt", RAW)
    assert receipt["status"] == "completed"
    assert receipt["duplicate"] is False
