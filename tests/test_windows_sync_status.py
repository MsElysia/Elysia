"""Deterministic sync-status evidence regressions; no git, network or user data."""
from __future__ import annotations

from types import SimpleNamespace
import json
import subprocess

import pytest

from tools.windows_sync import gitutil

from tools.windows_sync import sync_check

SHA = "a" * 40
OTHER_SHA = "b" * 40
PREVIOUS_CHECK = "2026-10-31T12:00:00+00:00"


def _status(monkeypatch, tmp_path, *, dirty=False, fetch=True,
            ahead=0, behind=0, release_sha=SHA,
            release_evidence="git_checkout", release_dirty=False,
            remote_sha=SHA, fetch_failed=False):
    dev = tmp_path / "dev"
    dev.mkdir(exist_ok=True)
    release = tmp_path / "release"
    release.mkdir(exist_ok=True)
    saved = []
    monkeypatch.setattr(sync_check, "dev_root", lambda: dev)
    monkeypatch.setattr(sync_check, "release_root", lambda: release)
    monkeypatch.setattr(sync_check, "status_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr(sync_check, "load_json", lambda path: {
        "last_successful_check_utc": PREVIOUS_CHECK
    })
    monkeypatch.setattr(sync_check, "save_json", lambda path, data: saved.append(dict(data)))
    monkeypatch.setattr(sync_check.gitutil, "worktree_state", lambda path: SimpleNamespace(
        head=SHA, branch="integration/windows-canonical", dirty=dirty
    ))
    def fetch_remote(*args):
        if fetch_failed:
            raise gitutil.GitError("synthetic fetch failure")
    monkeypatch.setattr(sync_check.gitutil, "fetch", fetch_remote)
    monkeypatch.setattr(sync_check.gitutil, "remote_ref_sha", lambda *args: remote_sha)
    monkeypatch.setattr(sync_check.gitutil, "ahead_behind", lambda *args: (ahead, behind))
    monkeypatch.setattr(sync_check, "read_release_identity", lambda path: (
        release_sha, release_evidence, release_dirty
    ), raising=False)
    monkeypatch.setattr(sync_check, "read_release_sha", lambda path: release_sha)
    result = sync_check.build_status(do_fetch=fetch)
    assert saved and saved[-1] == result
    return result


def test_fresh_clean_equal_shas_remain_synchronized(monkeypatch, tmp_path):
    result = _status(monkeypatch, tmp_path)
    assert result["synchronization_status"] == "synchronized"
    assert result["release_verification_status"] == "matches_github_and_dev"
    assert result["fetch_ok"] is True
    assert result["last_successful_check_utc"] != PREVIOUS_CHECK


def test_dirty_equal_shas_are_not_verified_synchronized(monkeypatch, tmp_path):
    result = _status(monkeypatch, tmp_path, dirty=True)
    assert result["divergence"] == "identical"  # commit history only
    assert result["synchronization_status"] == "local_uncommitted_changes"
    assert result["release_verification_status"] == "source_sha_matches_but_dev_dirty"
    assert not result["pending_updates"]  # no remote commits pending
    assert any("uncommitted" in note for note in result["notes"])


def test_skipped_fetch_preserves_prior_success_and_marks_cached(monkeypatch, tmp_path):
    result = _status(monkeypatch, tmp_path, fetch=False)
    assert result["fetch_attempted"] is False
    assert result["fetch_ok"] is False
    assert result["last_successful_check_utc"] == PREVIOUS_CHECK
    assert result["synchronization_status"] == "cached_sha_match_unverified"
    assert result["release_verification_status"] == "source_sha_matches_cached_remote"


def test_dirty_and_no_fetch_do_not_look_verified(monkeypatch, tmp_path):
    result = _status(monkeypatch, tmp_path, dirty=True, fetch=False)
    assert result["synchronization_status"] == "local_uncommitted_changes"
    assert result["release_verification_status"] == "source_sha_matches_but_dev_dirty"
    assert result["last_successful_check_utc"] == PREVIOUS_CHECK


def test_git_comparison_failure_is_degraded_not_diverged(monkeypatch, tmp_path):
    result = _status(monkeypatch, tmp_path, ahead=-1, behind=-1, release_sha=OTHER_SHA)
    assert result["synchronization_status"] == "degraded"
    assert result["divergence"] == "unknown"
    assert result["pending_updates"] is True
    assert result["errors"]
    assert result["release_verification_status"] == "stale_or_mismatch"
    assert result["last_successful_check_utc"] == PREVIOUS_CHECK


def test_remote_ahead_remains_updates_available(monkeypatch, tmp_path):
    result = _status(monkeypatch, tmp_path, behind=2, release_sha=OTHER_SHA)
    assert result["synchronization_status"] == "updates_available"
    assert result["pending_updates"] is True
    assert result["release_verification_status"] == "stale_or_mismatch"


def test_equal_release_sha_does_not_claim_running_process(monkeypatch, tmp_path):
    result = _status(monkeypatch, tmp_path)
    assert result["installed_release_source_sha"] == SHA
    assert result["installed_runtime_sha"] == SHA  # legacy alias only
    assert result["release_source_evidence"] == "git_checkout"
    assert result["release_source_dirty"] is False
    assert result["running_runtime_sha"] is None
    assert result["running_runtime_verification"] == "not_checked"
    assert any("active process was not verified" in n for n in result["notes"])


def test_dirty_release_checkout_never_reports_verified_parity(monkeypatch, tmp_path):
    result = _status(monkeypatch, tmp_path, release_dirty=True)
    assert result["release_verification_status"] == "release_source_dirty"
    assert result["release_source_dirty"] is True
    assert result["pending_updates"] is True
    assert result["running_runtime_sha"] is None


def test_marker_identity_is_not_trusted_for_release_parity(monkeypatch, tmp_path):
    result = _status(monkeypatch, tmp_path, release_evidence="marker_unverified")
    assert result["release_verification_status"] == "release_source_unverified_marker"
    assert result["pending_updates"] is True


def test_missing_or_unreadable_release_not_reported_operational(monkeypatch, tmp_path):
    missing = _status(monkeypatch, tmp_path, release_sha=None, release_evidence="missing", release_dirty=None)
    assert missing["release_verification_status"] == "not_installed"
    inaccessible = _status(monkeypatch, tmp_path, release_sha=None, release_evidence="unavailable", release_dirty=None)
    assert inaccessible["release_verification_status"] == "release_source_unavailable"
    assert inaccessible["running_runtime_sha"] is None


def test_release_identity_reads_git_checkout_dirty_bit(monkeypatch, tmp_path):
    release = tmp_path / "release"
    release.mkdir()
    (release / ".git").mkdir()
    monkeypatch.setattr(sync_check.gitutil, "run_git", lambda *a, **k: SimpleNamespace(stdout=str(release)))
    monkeypatch.setattr(sync_check.gitutil, "worktree_state", lambda root, **kw: SimpleNamespace(
        head=SHA, dirty=True
    ))
    assert sync_check.read_release_identity(release) == (SHA, "git_checkout", True)


def test_release_identity_marker_is_unverified_and_rejects_invalid_sha(monkeypatch, tmp_path):
    release = tmp_path / "release"
    release.mkdir()
    monkeypatch.setattr(sync_check.gitutil, "worktree_state", lambda root: (
        (_ for _ in ()).throw(gitutil.GitError("not a checkout"))
    ))
    marker = release / "RELEASE_SHA.txt"
    marker.write_text(SHA, encoding="utf-8")
    assert sync_check.read_release_identity(release) == (SHA, "marker_unverified", None)
    marker.write_text("truncated-sha", encoding="utf-8")
    assert sync_check.read_release_identity(release) == (None, "invalid_marker", None)


@pytest.mark.parametrize(("ahead", "behind", "expected", "divergence"), [
    (2, 0, "local_ahead_unpushed", "local_ahead"),
    (0, 2, "updates_available", "remote_ahead"),
    (2, 3, "diverged", "diverged"),
])
def test_fetched_history_statuses(monkeypatch, tmp_path, ahead, behind, expected, divergence):
    status = _status(monkeypatch, tmp_path, ahead=ahead, behind=behind)
    assert status["synchronization_status"] == expected and status["divergence"] == divergence
    assert status["github_sha_evidence"] == "fetched_tracking_ref"
    assert status["pending_updates"] == (behind > 0)


@pytest.mark.parametrize("fetch", [True, False])
def test_missing_tracking_ref_is_unknown(monkeypatch, tmp_path, fetch):
    status = _status(monkeypatch, tmp_path, fetch=fetch, remote_sha=None)
    assert status["synchronization_status"] == "degraded"
    assert status["github_sha"] is None and status["github_sha_evidence"] == "unavailable"
    assert status["divergence"] == "unknown"
    assert status["last_successful_check_utc"] == PREVIOUS_CHECK


@pytest.mark.parametrize(("ahead", "behind"), [(-1, 0), (0, -1)])
def test_partial_failed_compare_has_no_usable_counts(monkeypatch, tmp_path, ahead, behind):
    status = _status(monkeypatch, tmp_path, ahead=ahead, behind=behind)
    assert status["synchronization_status"] == "degraded"
    assert status["ahead"] is status["behind"] is None
    assert status["divergence"] == "unknown" and status["errors"]
    assert status["last_successful_check_utc"] == PREVIOUS_CHECK


def test_fetch_failure_does_not_claim_cached_or_release_parity(monkeypatch, tmp_path):
    status = _status(monkeypatch, tmp_path, fetch_failed=True)
    assert status["fetch_attempted"] and not status["fetch_ok"]
    assert status["synchronization_status"] == "degraded"
    assert status["release_verification_status"] == "unknown"
    assert status["last_successful_check_utc"] == PREVIOUS_CHECK


def test_marker_corrupt_non_utf8_and_missing(monkeypatch, tmp_path):
    release = tmp_path / "release"
    assert sync_check.read_release_identity(release) == (None, "missing", None)
    release.mkdir()
    assert sync_check.read_release_identity(release) == (None, "unavailable", None)
    marker = release / "RELEASE_SHA.txt"
    marker.write_bytes(b"\xff\xfe")
    assert sync_check.read_release_identity(release) == (None, "invalid_marker", None)
    marker.write_text("synthetic-not-a-commit", encoding="utf-8")
    assert sync_check.read_release_sha(release) is None
    marker.write_text(SHA.upper(), encoding="utf-8")
    assert sync_check.read_release_sha(release) == SHA
    marker.unlink()
    marker.mkdir()
    assert sync_check.read_release_identity(release) == (None, "unavailable", None)


def test_real_local_git_source_and_nested_marker(monkeypatch, tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    git("init")
    (repo / "tracked.txt").write_text("synthetic", encoding="utf-8")
    git("add", "tracked.txt")
    git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid", "commit", "-m", "fixture")
    sha = git("rev-parse", "HEAD")
    assert sync_check.read_release_identity(repo) == (sha, "git_checkout", False)
    (repo / "tracked.txt").write_text("changed", encoding="utf-8")
    assert sync_check.read_release_identity(repo) == (sha, "git_checkout", True)
    nested = repo / "nested"
    nested.mkdir()
    (nested / "RELEASE_SHA.txt").write_text(OTHER_SHA, encoding="utf-8")
    assert sync_check.read_release_identity(nested) == (OTHER_SHA, "marker_unverified", None)


def test_actual_status_report_cli_json_and_legacy_scope(monkeypatch, tmp_path, capsys):
    from tools.windows_sync import status_report
    result = _status(monkeypatch, tmp_path, fetch=False)
    monkeypatch.setattr(sync_check, "build_status", lambda **kw: result)
    monkeypatch.setattr(status_report, "build_status", lambda **kw: result)
    assert sync_check.main(["--no-fetch", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["running_runtime_sha"] is None
    assert sync_check.main(["--no-fetch"]) == 0
    text = capsys.readouterr().out
    assert "legacy source alias" in text and "NOT VERIFIED" in text
    assert "release_verification:   source_sha_matches_cached_remote" in text
    assert "NOT TESTED HERE: installed app startup" in text
    assert status_report.main([]) == 0
    text = capsys.readouterr().out
    assert "cached_tracking_ref" in text and "NOT VERIFIED" in text
    assert text.count("NOT TESTED BY THIS CHECK") == 3
    assert status_report.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["installed_runtime_sha"] == SHA
    old = status_report.render_text({"installed_runtime_sha": SHA})
    assert SHA in old and "NOT VERIFIED" in old and "unknown (legacy status)" in old
