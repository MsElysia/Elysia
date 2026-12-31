"""Regression coverage for relative project-root default memory paths."""

import logging
from pathlib import Path

import pytest

from project_guardian.memory_paths import MEMORY_FILEPATH_KEY, resolve_memory_paths


def _expected_default(cwd: Path, root: Path) -> Path:
    return (cwd / root / "guardian_memory.json").resolve()


@pytest.mark.parametrize("relative_root", [Path("sandbox"), Path("sandbox") / "nested"])
def test_relative_project_root_default_is_not_joined_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative_root: Path
) -> None:
    monkeypatch.chdir(tmp_path)

    result = resolve_memory_paths({}, relative_root)
    expected = _expected_default(tmp_path, relative_root)

    assert Path(result[MEMORY_FILEPATH_KEY]) == expected
    vectors = result["vector_memory_config"]
    assert Path(vectors["index_path"]) == expected.parent / "vectors" / "index.faiss"
    assert Path(vectors["metadata_path"]) == expected.parent / "vectors" / "metadata.json"


@pytest.mark.parametrize(
    "project_root",
    [Path("."), None],
)
def test_dot_or_omitted_root_defaults_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_root: Path | None
) -> None:
    monkeypatch.chdir(tmp_path)

    result = resolve_memory_paths({}, project_root)

    assert Path(result[MEMORY_FILEPATH_KEY]) == (tmp_path / "guardian_memory.json").resolve()


def test_absolute_root_default_and_explicit_paths_are_preserved(
    tmp_path: Path,
) -> None:
    absolute_root = (tmp_path / "absolute").resolve()
    result = resolve_memory_paths({}, absolute_root)
    assert Path(result[MEMORY_FILEPATH_KEY]) == absolute_root / "guardian_memory.json"

    explicit_relative = resolve_memory_paths(
        {"memory_filepath": "custom/memory.json"},
        absolute_root,
    )
    assert Path(explicit_relative[MEMORY_FILEPATH_KEY]) == (
        absolute_root / "custom" / "memory.json"
    ).resolve()

    explicit_absolute_path = (tmp_path / "outside" / "memory.json").resolve()
    explicit_absolute = resolve_memory_paths(
        {"memory_file": str(explicit_absolute_path)},
        absolute_root,
    )
    assert Path(explicit_absolute[MEMORY_FILEPATH_KEY]) == explicit_absolute_path


def test_blank_aliases_use_default_without_mutating_input_or_writing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = {
        "memory_filepath": "   ",
        "memory_file": "\t",
        "memory_path": " \n ",
        "vector_memory_config": {
            "index_path": "custom/index.faiss",
            "metadata_path": "custom/metadata.json",
        },
    }
    original = {
        "memory_filepath": config["memory_filepath"],
        "memory_file": config["memory_file"],
        "memory_path": config["memory_path"],
        "vector_memory_config": dict(config["vector_memory_config"]),
    }

    with caplog.at_level(logging.INFO):
        result = resolve_memory_paths(config, tmp_path / "sandbox")

    assert Path(result[MEMORY_FILEPATH_KEY]) == (
        tmp_path / "sandbox" / "guardian_memory.json"
    ).resolve()
    assert result["vector_memory_config"] == original["vector_memory_config"]
    assert config == original
    assert list(tmp_path.rglob("*")) == []
    assert not any(str(tmp_path) in record.getMessage() for record in caplog.records)


def test_absolute_root_defaults_and_absolute_explicit_paths_do_not_resolve_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lexical_root = tmp_path / "alias" / ".." / "real"
    explicit = tmp_path / "outside" / "memory.json"

    def fail_resolve(_path: Path) -> Path:
        raise OSError("irrelevant root resolution must not run")

    monkeypatch.setattr(Path, "resolve", fail_resolve)

    default_result = resolve_memory_paths({}, lexical_root)
    assert default_result[MEMORY_FILEPATH_KEY] == str(
        lexical_root / "guardian_memory.json"
    )

    explicit_result = resolve_memory_paths(
        {"memory_filepath": str(explicit)}, lexical_root
    )
    assert explicit_result[MEMORY_FILEPATH_KEY] == str(explicit)
