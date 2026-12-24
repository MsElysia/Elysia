"""Sync-status evidence regressions using doubles and disposable local Git; no external network or user data."""
from __future__ import annotations

from types import SimpleNamespace
import json
import subprocess

import pytest

from tools.windows_sync import gitutil

from tools.windows_sync import sync_check, sync_integrate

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
    monkeypatch.setattr(sync_check, "_own_worktree", lambda path: (SHA, "integration/windows-canonical", dirty), raising=False)
    monkeypatch.setattr(sync_check, "_index_masked", lambda path: False, raising=False)
    monkeypatch.setattr(sync_check.gitutil, "worktree_state", lambda path, **kw: SimpleNamespace(
        head=SHA, branch="integration/windows-canonical", dirty=dirty
    ))
    def fetch_remote(*args):
        if fetch_failed:
            raise gitutil.GitError("synthetic fetch failure")
        return remote_sha
    monkeypatch.setattr(sync_check, "_observe_remote", fetch_remote, raising=False)
    monkeypatch.setattr(sync_check.gitutil, "fetch", fetch_remote)
    monkeypatch.setattr(sync_check, "_tracking_sha", lambda *args: remote_sha, raising=False)
    monkeypatch.setattr(sync_check.gitutil, "remote_ref_sha", lambda *args: remote_sha)
    monkeypatch.setattr(sync_check, "_history_counts", lambda *args: (ahead, behind), raising=False)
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
    monkeypatch.setattr(sync_check, "_own_worktree", lambda path: (SHA, None, True), raising=False)
    monkeypatch.setattr(sync_check, "_index_masked", lambda path: False, raising=False)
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
    assert status["github_sha_evidence"] == "observed_remote_ref"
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


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        env=gitutil.isolated_git_environment(),
    ).stdout.strip()


def _commit(repo, name):
    (repo / "tracked.txt").write_text(name, encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
         "commit", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def local_sync(monkeypatch, tmp_path):
    # Every Git fetch/push/checkout touches only synthetic paths; no remote URLs.
    dev, remote, release, state = [tmp_path / name for name in ("dev", "remote", "release", "state")]
    for root in (dev, remote, state):
        root.mkdir()
    _git(remote, "init", "--bare")
    _git(dev, "init")
    sha = _commit(dev, "synthetic initial")
    _git(dev, "branch", "-M", "integration/windows-canonical")
    _git(dev, "remote", "add", "origin", str(remote))
    _git(dev, "push", "origin", "HEAD:refs/heads/integration/windows-canonical")
    _git(dev, "worktree", "add", "--detach", str(release), sha)
    for name, root in (("ELYSIA_DEV_ROOT", dev), ("ELYSIA_RELEASE_ROOT", release),
                       ("ELYSIA_SYNC_STATE_ROOT", state)):
        monkeypatch.setenv(name, str(root))
    (state / "sync_status.json").write_text(
        json.dumps({"last_successful_check_utc": PREVIOUS_CHECK}), encoding="utf-8")
    return SimpleNamespace(dev=dev, remote=remote, release=release, state=state,
                           sha=sha, root=tmp_path)


def test_real_clean_fetched_positive_and_actual_report_persistence(local_sync, capsys):
    from tools.windows_sync import status_report
    ctx = local_sync
    assert status_report.main(["--fetch", "--write", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == json.loads((ctx.state / "sync_status.json").read_text(encoding="utf-8"))
    assert result["github_sha"] == result["local_development_sha"] == result["installed_release_source_sha"] == ctx.sha
    assert result["fetch_attempted"] and result["fetch_ok"]
    assert result["github_sha_evidence"] == "observed_remote_ref"
    assert result["synchronization_status"] == "synchronized"
    assert result["release_verification_status"] == "matches_github_and_dev"
    assert result["release_source_evidence"] == "git_checkout"
    assert result["release_source_dirty"] is False and result["dev_dirty"] is False
    assert result["pending_updates"] is False and result["remote_updates_pending"] is False
    assert result["last_successful_check_utc"] != PREVIOUS_CHECK
    report = (ctx.state / "report.txt").read_text(encoding="utf-8")
    assert "NOT VERIFIED" in report and report.count("NOT TESTED BY THIS CHECK") == 3
    assert result["running_runtime_sha"] is None
    assert sync_check.main(["--no-fetch", "--json"]) == 0
    cached = json.loads(capsys.readouterr().out)
    assert cached["synchronization_status"] == "cached_sha_match_unverified"
    assert cached["last_successful_check_utc"] == result["last_successful_check_utc"]
    assert cached["remote_updates_pending"] is None and not cached["fetch_ok"]


def test_real_fetch_explicit_refspec_overrides_refspec_excluding_canonical(local_sync):
    ctx = local_sync
    first = sync_check.build_status(do_fetch=True)
    publisher = ctx.root / "publisher"
    _git(ctx.dev, "worktree", "add", "--detach", str(publisher), ctx.sha)
    new_sha = _commit(publisher, "synthetic remote update")
    _git(publisher, "push", "origin", "HEAD:refs/heads/integration/windows-canonical")
    # Push may refresh the shared tracking ref, so explicitly restore the
    # pre-existing cached ref to reproduce the stale-data condition.
    _git(ctx.dev, "update-ref", "refs/remotes/origin/integration/windows-canonical", ctx.sha)
    _git(ctx.dev, "config", "--replace-all", "remote.origin.fetch",
         "+refs/heads/other:refs/remotes/origin/other")
    # Existing unrelated branch makes a generic fetch succeed, but it
    # cannot establish the intended canonical ref.
    _git(ctx.remote, "update-ref", "refs/heads/other", ctx.sha)
    cached = sync_check.build_status(do_fetch=False)
    assert cached["github_sha"] == ctx.sha
    assert cached["last_successful_check_utc"] == first["last_successful_check_utc"]
    result = sync_check.build_status(do_fetch=True)
    assert result["fetch_ok"] and result["github_sha"] == new_sha
    assert result["synchronization_status"] == "updates_available"
    assert result["ahead"] == 0 and result["behind"] == 1
    assert result["pending_updates"] is True and result["remote_updates_pending"] is True
    assert result["release_verification_status"] == "matches_dev"


def test_real_linked_dev_and_hostile_git_overrides(local_sync, monkeypatch):
    ctx = local_sync
    linked = ctx.root / "linked-dev"
    _git(ctx.dev, "worktree", "add", "--detach", str(linked), ctx.sha)
    decoy = ctx.root / "decoy"
    decoy.mkdir()
    _git(decoy, "init")
    decoy_sha = _commit(decoy, "not the intended checkout")
    assert decoy_sha != ctx.sha
    _git(ctx.dev, "config", "status.showUntrackedFiles", "no")
    monkeypatch.setenv("ELYSIA_DEV_ROOT", str(linked))
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "remote.origin.url")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(decoy))
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "status.showUntrackedFiles")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "no")
    (linked / "untracked.txt").write_text("synthetic", encoding="utf-8")
    result = sync_check.build_status(do_fetch=True)
    assert result["local_development_sha"] == result["github_sha"] == ctx.sha
    assert result["dev_dirty"] is True and result["fetch_ok"] is True
    assert result["synchronization_status"] == "local_uncommitted_changes"
    assert result["release_verification_status"] == "source_sha_matches_but_dev_dirty"
    assert result["remote_updates_pending"] is False
    assert _git(decoy, "rev-parse", "HEAD") == decoy_sha


@pytest.mark.parametrize("kind", ["nested", "plain", "unborn"])
def test_real_invalid_dev_root_blocks_before_fetch(local_sync, monkeypatch, kind):
    ctx = local_sync
    root = (ctx.dev if kind == "nested" else ctx.root) / kind
    root.mkdir()
    if kind == "unborn":
        _git(root, "init")
    monkeypatch.setenv("ELYSIA_DEV_ROOT", str(root))
    status = sync_check.build_status(do_fetch=True)
    assert status["synchronization_status"] == "blocked"
    assert status["fetch_requested"] and not status["fetch_attempted"] and not status["fetch_ok"]
    assert status["github_sha"] is status["local_development_sha"] is None
    assert status["last_successful_check_utc"] == PREVIOUS_CHECK
    assert status["remote_updates_pending"] is None


def test_real_missing_remote_branch_does_not_bless_stale_ref(local_sync):
    ctx = local_sync
    _git(ctx.remote, "update-ref", "-d", "refs/heads/integration/windows-canonical")
    # An unrelated remote branch allows a generic fetch to succeed; the
    # requested canonical branch still does not exist.
    _git(ctx.remote, "update-ref", "refs/heads/other", ctx.sha)
    assert _git(ctx.dev, "rev-parse", "refs/remotes/origin/integration/windows-canonical") == ctx.sha
    result = sync_check.build_status(do_fetch=True)
    assert result["synchronization_status"] == "degraded"
    assert result["fetch_attempted"] and not result["fetch_ok"]
    assert result["github_sha"] is None and result["github_sha_evidence"] == "unavailable"
    assert result["last_successful_check_utc"] == PREVIOUS_CHECK
    assert result["pending_updates"] and result["remote_updates_pending"] is None


def test_real_invalid_cached_tracking_ref_is_not_a_commit(local_sync):
    ctx = local_sync
    blob = _git(ctx.dev, "hash-object", "tracked.txt")
    _git(ctx.dev, "update-ref", "refs/remotes/origin/integration/windows-canonical", blob)
    result = sync_check.build_status(do_fetch=False)
    assert result["synchronization_status"] == "degraded"
    assert result["github_sha"] is None and result["github_sha_evidence"] == "unavailable"
    assert result["remote_updates_pending"] is None
    assert result["last_successful_check_utc"] == PREVIOUS_CHECK


def test_real_checkout_failed_revision_count_has_no_partial_success(local_sync, monkeypatch):
    original = gitutil.run_git
    def fail_count(root, args, **kwargs):
        if ["rev-list", "--count"] == args[-3:-1]:
            assert kwargs.get("isolated_env") is True
            raise gitutil.GitError("synthetic compare failure")
        return original(root, args, **kwargs)
    monkeypatch.setattr(gitutil, "run_git", fail_count)
    result = sync_check.build_status(do_fetch=True)
    assert result["fetch_ok"] is True
    assert result["synchronization_status"] == "degraded"
    assert result["divergence"] == "unknown"
    assert result["ahead"] is result["behind"] is None
    assert result["remote_updates_pending"] is None
    assert result["last_successful_check_utc"] == PREVIOUS_CHECK
    assert result["pending_updates"] is True


def test_real_stale_release_checkout_and_dirty_release_have_distinct_states(local_sync):
    ctx = local_sync
    _commit(ctx.release, "different released source")
    first = sync_check.build_status(do_fetch=True)
    assert first["release_source_evidence"] == "git_checkout"
    assert first["release_verification_status"] == "stale_or_mismatch"
    assert first["remote_updates_pending"] is False and first["pending_updates"] is True
    (ctx.release / "untracked.txt").write_text("dirty release", encoding="utf-8")
    second = sync_check.build_status(do_fetch=True)
    assert second["release_verification_status"] == "release_source_dirty"
    assert second["release_source_dirty"] is True
    assert second["running_runtime_sha"] is None


def _advance_remote(ctx):
    publisher = ctx.root / "publisher"
    _git(ctx.dev, "worktree", "add", "--detach", str(publisher), ctx.sha)
    new_sha = _commit(publisher, "new synthetic remote commit")
    _git(publisher, "push", "origin", "HEAD:refs/heads/integration/windows-canonical")
    _git(ctx.dev, "update-ref", "refs/remotes/origin/integration/windows-canonical", ctx.sha)
    return new_sha


def _git_file(root, name):
    from pathlib import Path
    path = Path(_git(root, "rev-parse", "--git-path", name))
    return path if path.is_absolute() else root / path


def _local_snapshot(root):
    # --no-optional-locks prevents this observation from refreshing index bytes.
    return {
        "head": _git(root, "rev-parse", "HEAD"),
        "heads": _git(root, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/"),
        "index": _git_file(root, "index").read_bytes(),
        "working": (root / "tracked.txt").read_bytes(),
        "porcelain": _git(root, "--no-optional-locks", "status", "--porcelain=v1"),
    }


@pytest.mark.parametrize("target", ["nonchecked", "checked", "chain"])
def test_real_symbolic_tracking_destination_preserves_local_checkout(local_sync, target):
    ctx = local_sync
    new_sha = _advance_remote(ctx)
    _git(ctx.dev, "branch", "nonchecked", ctx.sha)
    ref = "refs/remotes/origin/integration/windows-canonical"
    local_target = "refs/heads/integration/windows-canonical" if target == "checked" else "refs/heads/nonchecked"
    if target == "chain":
        _git(ctx.dev, "symbolic-ref", "refs/remotes/origin/alias", local_target)
        destination = "refs/remotes/origin/alias"
    else:
        destination = local_target
    _git(ctx.dev, "symbolic-ref", ref, destination)
    before = _full_snapshot(ctx.dev)
    result = sync_check.build_status(do_fetch=True)
    assert result["github_sha"] == new_sha and result["fetch_ok"]
    assert _full_snapshot(ctx.dev) == before
    assert _git(ctx.dev, "symbolic-ref", "--no-recurse", ref) == destination
    cached = sync_check.build_status(do_fetch=False)
    assert cached["synchronization_status"] == "degraded"
    assert cached["github_sha"] is None and not cached["fetch_ok"]
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    assert _full_snapshot(ctx.dev) == before


def test_real_safe_observation_keeps_direct_cache_without_local_mutation(local_sync):
    ctx = local_sync
    fresh = _advance_remote(ctx)
    before = _full_snapshot(ctx.dev)
    result = sync_check.build_status(do_fetch=True)
    assert _full_snapshot(ctx.dev) == before
    assert result["github_sha"] == fresh and result["fetch_ok"] is True
    assert result["behind"] == 1 and result["remote_updates_pending"] is True
    assert _git(ctx.dev, "rev-parse", "refs/remotes/origin/integration/windows-canonical") == ctx.sha
    cached = sync_check.build_status(do_fetch=False)
    assert cached["github_sha"] == ctx.sha and not cached["fetch_ok"]
    assert cached["remote_updates_pending"] is None


def test_tracking_ref_appearing_during_query_never_moves_local_branch(local_sync, monkeypatch):
    ctx = local_sync
    fresh = _advance_remote(ctx)
    ref = "refs/remotes/origin/integration/windows-canonical"
    _git(ctx.dev, "branch", "nonchecked", ctx.sha)
    before = _local_snapshot(ctx.dev)
    old_run = gitutil.run_git
    raced = []
    def replace_at_query(root, args, **kw):
        if "ls-remote" in args:
            _git(root, "symbolic-ref", ref, "refs/heads/nonchecked")
            raced.append(True)
        return old_run(root, args, **kw)
    monkeypatch.setattr(gitutil, "run_git", replace_at_query)
    result = sync_check.build_status(do_fetch=True)
    assert raced and result["github_sha"] == fresh
    assert _local_snapshot(ctx.dev) == before
    assert _git(ctx.dev, "symbolic-ref", "--no-recurse", ref) == "refs/heads/nonchecked"
    assert _git(ctx.dev, "rev-parse", "refs/heads/nonchecked") == ctx.sha


@pytest.mark.parametrize("flag", ["assume-unchanged", "skip-worktree"])
@pytest.mark.parametrize("which", ["dev", "release"])
def test_real_masked_index_is_unverified_without_changing_flags(local_sync, flag, which):
    ctx = local_sync
    root = getattr(ctx, which)
    _git(root, "update-index", "--" + flag, "tracked.txt")
    (root / "tracked.txt").write_text("changed but hidden by Git", encoding="utf-8")
    before = _local_snapshot(root)
    flags_before = _git(root, "ls-files", "-v")
    result = sync_check.build_status(do_fetch=True)
    assert _local_snapshot(root) == before
    assert _git(root, "ls-files", "-v") == flags_before
    assert result["pending_updates"] is True
    assert result["running_runtime_sha"] is None
    assert any("not full-byte content attestation" in note for note in result["notes"])
    if which == "dev":
        assert result["synchronization_status"] == "blocked"
        assert result["dev_index_masked"] is True and result["dev_dirty"] is None
        assert not result["fetch_attempted"] and result["github_sha"] is None
    else:
        assert result["release_verification_status"] == "release_source_index_masked_unverified"
        assert result["release_source_evidence"] == "git_checkout_index_masked"
        assert result["release_source_dirty"] is None


def test_missing_direct_cache_remains_missing_until_explicit_integration(local_sync):
    ctx = local_sync
    fresh = _advance_remote(ctx)
    tracking = "refs/remotes/origin/integration/windows-canonical"
    _git(ctx.dev, "update-ref", "-d", tracking)
    before = _full_snapshot(ctx.dev)
    result = sync_check.build_status(do_fetch=True)
    assert _full_snapshot(ctx.dev) == before
    assert result["fetch_ok"] and result["github_sha"] == fresh
    assert _resolve_ref(ctx.dev, tracking) is None
    integrated = sync_integrate.integrate(allow_merge=False)
    assert integrated["ok"] and integrated["after"] == fresh, integrated
    assert _resolve_ref(ctx.dev, tracking) == fresh


def _resolve_ref(root, ref):
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", ref],
        capture_output=True, text=True, env=gitutil.isolated_git_environment(),
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


@pytest.mark.parametrize("kind", ["direct", "nested", "chain", "linked"])
def test_dangling_local_head_alias_cannot_acquire_identity(local_sync, monkeypatch, kind):
    from pathlib import Path
    ctx = local_sync
    fresh = _advance_remote(ctx)
    tracking = "refs/remotes/origin/integration/windows-canonical"
    _git(ctx.dev, "update-ref", "-d", tracking)
    alias = "refs/heads/aliases-missing-cache"
    destination = tracking
    if kind == "nested":
        alias = "refs/heads/nested/deeper/aliases-missing-cache"
    if kind == "chain":
        alias = "refs/heads/nested/alias-chain"
        destination = "refs/remotes/origin/alias-chain"
        _git(ctx.dev, "symbolic-ref", destination, tracking)
    _git(ctx.dev, "symbolic-ref", alias, destination)
    dev = ctx.dev
    if kind == "linked":
        dev = ctx.root / "shared-linked-dev"
        _git(ctx.dev, "worktree", "add", "--detach", str(dev), ctx.sha)
        monkeypatch.setenv("ELYSIA_DEV_ROOT", str(dev))
    common = Path(_git(dev, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    raw_alias = common / alias
    raw_before = raw_alias.read_bytes()
    before = _local_snapshot(dev)
    # Git enumeration omits this ref; raw common-dir storage is the evidence.
    assert alias not in before["heads"]
    assert _resolve_ref(dev, alias) is None and _resolve_ref(dev, tracking) is None
    assert fresh != ctx.sha
    result = sync_check.build_status(do_fetch=True)
    assert _local_snapshot(dev) == before
    assert raw_alias.read_bytes() == raw_before
    assert _git(dev, "symbolic-ref", "--no-recurse", alias) == destination
    assert _resolve_ref(dev, alias) is None and _resolve_ref(dev, tracking) is None
    assert result["github_sha"] == fresh and result["fetch_ok"]
    before_full = _full_snapshot(dev)
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    assert _full_snapshot(dev) == before_full


def test_dangling_local_alias_appearing_at_query_remains_dangling(local_sync, monkeypatch):
    ctx = local_sync
    fresh = _advance_remote(ctx)
    tracking = "refs/remotes/origin/integration/windows-canonical"
    alias = "refs/heads/nested/late-dangling"
    _git(ctx.dev, "update-ref", "-d", tracking)
    before = _local_snapshot(ctx.dev)
    original = gitutil.run_git
    inserted = []
    def insert_at_query(root, args, **kwargs):
        if "ls-remote" in args:
            _git(root, "symbolic-ref", alias, tracking)
            inserted.append(True)
        return original(root, args, **kwargs)
    monkeypatch.setattr(gitutil, "run_git", insert_at_query)
    result = sync_check.build_status(do_fetch=True)
    assert inserted and _local_snapshot(ctx.dev) == before
    assert _git(ctx.dev, "symbolic-ref", "--no-recurse", alias) == tracking
    assert _resolve_ref(ctx.dev, tracking) is None and _resolve_ref(ctx.dev, alias) is None
    assert result["fetch_ok"] and result["github_sha"] == fresh


def test_packed_direct_heads_allow_safe_missing_cache_recovery(local_sync):
    ctx = local_sync
    fresh = _advance_remote(ctx)
    tracking = "refs/remotes/origin/integration/windows-canonical"
    _git(ctx.dev, "pack-refs", "--all", "--prune")
    _git(ctx.dev, "update-ref", "-d", tracking)
    before = _local_snapshot(ctx.dev)
    result = sync_check.build_status(do_fetch=True)
    assert _local_snapshot(ctx.dev) == before
    assert result["fetch_ok"] and result["github_sha"] == fresh
    assert _resolve_ref(ctx.dev, tracking) is None
    integrated = sync_integrate.integrate(allow_merge=False)
    assert integrated["ok"] and integrated["after"] == fresh
    assert _resolve_ref(ctx.dev, tracking) == fresh


def test_other_linked_worktree_dangling_head_is_not_blessed(local_sync):
    ctx = local_sync
    _advance_remote(ctx)
    tracking = "refs/remotes/origin/integration/windows-canonical"
    _git(ctx.dev, "update-ref", "-d", tracking)
    other = ctx.root / "other-linked"
    _git(ctx.dev, "worktree", "add", "--detach", str(other), ctx.sha)
    # This is not a local branch alias; it is another worktree HEAD that
    # would acquire an identity when the shared tracking cache is created.
    _git(other, "symbolic-ref", "HEAD", tracking)
    head_file = _git_file(other, "HEAD")
    raw = head_file.read_bytes()
    before = _local_snapshot(ctx.dev)
    assert _resolve_ref(other, "HEAD") is None
    result = sync_check.build_status(do_fetch=True)
    assert result["fetch_ok"] and result["github_sha"] is not None
    before_full = _full_snapshot(ctx.dev)
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    assert _full_snapshot(ctx.dev) == before_full
    assert _resolve_ref(other, "HEAD") is None and _resolve_ref(ctx.dev, tracking) is None
    assert head_file.read_bytes() == raw
    assert _local_snapshot(ctx.dev) == before


@pytest.mark.parametrize("hazard", ["malformed", "unknown_backend", "bounded"])
def test_unverifiable_ref_storage_refuses_cache_update(local_sync, monkeypatch, hazard):
    from pathlib import Path
    ctx = local_sync
    _advance_remote(ctx)
    tracking = "refs/remotes/origin/integration/windows-canonical"
    _git(ctx.dev, "update-ref", "-d", tracking)
    original = gitutil.run_git
    if hazard == "malformed":
        common = Path(_git(ctx.dev, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        bad = common / "refs" / "heads" / "malformed"
        bad.write_bytes(b"not a valid loose ref")
    elif hazard == "unknown_backend":
        def backend(root, args, **kw):
            if args[-2:] == ["rev-parse", "--show-ref-format"]:
                return SimpleNamespace(stdout="unknown-storage")
            return original(root, args, **kw)
        monkeypatch.setattr(gitutil, "run_git", backend)
    else:
        monkeypatch.setattr(sync_integrate, "_MAX_STORAGE_ENTRIES", 0)
    before = _local_snapshot(ctx.dev)
    result = sync_check.build_status(do_fetch=True)
    assert _local_snapshot(ctx.dev) == before
    assert _resolve_ref(ctx.dev, tracking) is None
    # Passive observation is independent of mutation admission. Malformed
    # storage can still prevent local Git reads, but must never be changed.
    before_full = _full_snapshot(ctx.dev)
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    assert _full_snapshot(ctx.dev) == before_full


def _full_snapshot(root):
    """All Git files (including shared object/reflog storage) and checkout bytes."""
    import os
    from pathlib import Path
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    def tree(directory):
        result = {}
        for path in directory.rglob("*"):
            name = path.relative_to(directory).as_posix()
            if path.is_symlink():
                result[name] = ("link", os.readlink(path))
            elif path.is_file():
                result[name] = ("file", path.read_bytes())
            elif path.is_dir():
                result[name] = ("dir",)
        return result
    return tree(common), tree(root)


def _advance_external(ctx):
    publisher = ctx.root / "independent-publisher"
    _git(ctx.root, "clone", "--no-local", "--branch", "integration/windows-canonical",
         str(ctx.remote), str(publisher))
    fresh = _commit(publisher, "external update")
    _git(publisher, "push", "origin", "HEAD:refs/heads/integration/windows-canonical")
    assert gitutil.run_git(ctx.dev, ["cat-file", "-t", fresh], check=False).returncode != 0
    return fresh


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("target", ["tracked", "index", "outside"])
def test_redirected_tracking_reflog_is_never_written(local_sync, present, target):
    ctx = local_sync
    fresh = _advance_external(ctx)
    ref = "refs/remotes/origin/integration/windows-canonical"
    if not present:
        _git(ctx.dev, "update-ref", "-d", ref)
    canary = ctx.root / "outside-canary"
    canary.write_bytes(b"synthetic outside canary")
    destination = {"tracked": ctx.dev / "tracked.txt",
                   "index": _git_file(ctx.dev, "index"), "outside": canary}[target]
    log = _git_file(ctx.dev, "logs/" + ref)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.unlink(missing_ok=True)
    try:
        log.symlink_to(destination)
    except OSError:
        pytest.skip("host cannot create symlink fixture")
    before = _full_snapshot(ctx.dev)
    target_bytes = destination.read_bytes()
    result = sync_check.build_status(do_fetch=True)
    assert result["fetch_ok"] and result["github_sha"] == fresh
    assert result["ahead"] is result["behind"] is None
    assert result["remote_updates_pending"] is None
    assert result["synchronization_status"] == "degraded"
    assert result["last_successful_check_utc"] == PREVIOUS_CHECK
    assert _full_snapshot(ctx.dev) == before and destination.read_bytes() == target_bytes
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    assert _full_snapshot(ctx.dev) == before and destination.read_bytes() == target_bytes


def test_direct_dangling_oid_does_not_acquire_object(local_sync):
    ctx = local_sync
    fresh = _advance_external(ctx)
    ref = _git_file(ctx.dev, "refs/heads/sentinel")
    ref.write_text(fresh + "\n", encoding="ascii")
    before = _full_snapshot(ctx.dev)
    result = sync_check.build_status(do_fetch=True)
    assert result["github_sha"] == fresh and result["behind"] is None
    assert _full_snapshot(ctx.dev) == before
    assert gitutil.run_git(ctx.dev, ["cat-file", "-t", fresh], check=False).returncode != 0
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    assert _full_snapshot(ctx.dev) == before


@pytest.mark.parametrize("present", [False, True])
def test_remote_advance_observation_and_exact_integration_collision(local_sync, present):
    ctx = local_sync
    fresh = _advance_external(ctx)
    ref = "refs/remotes/origin/integration/windows-canonical"
    if not present:
        _git(ctx.dev, "update-ref", "-d", ref)
    _git(ctx.dev, "branch", "origin/integration/windows-canonical", ctx.sha)
    before = _full_snapshot(ctx.dev)
    result = sync_check.build_status(do_fetch=True)
    assert result["fetch_ok"] and result["github_sha"] == fresh
    assert result["github_sha_evidence"] == "observed_remote_ref"
    assert result["synchronization_status"] == "degraded"
    assert result["ahead"] is result["behind"] is None
    assert result["history_comparison_verified"] is False
    assert result["tracking_cache_refreshed"] is False
    assert result["last_successful_check_utc"] == PREVIOUS_CHECK
    assert _full_snapshot(ctx.dev) == before
    cached = sync_check.build_status(do_fetch=False)
    assert cached["github_sha"] == (ctx.sha if present else None)
    assert _full_snapshot(ctx.dev) == before
    integrated = sync_integrate.integrate(allow_merge=False)
    assert integrated["ok"] and integrated["action"] == "fast_forward", integrated
    assert integrated["after"] == fresh == _resolve_ref(ctx.dev, ref)
    assert _resolve_ref(ctx.dev, "refs/heads/origin/integration/windows-canonical") == ctx.sha
    assert (ctx.state / "last_integrate.json").is_file()
    assert sync_check.build_status(do_fetch=True)["synchronization_status"] == "synchronized"


@pytest.mark.parametrize("kind", ["dirty", "masked", "branch"])
def test_explicit_integrate_preflight_refuses_without_git_mutation(local_sync, kind):
    ctx = local_sync
    _advance_external(ctx)
    if kind == "dirty":
        (ctx.dev / "tracked.txt").write_text("synthetic dirty", encoding="utf-8")
    elif kind == "masked":
        _git(ctx.dev, "update-index", "--assume-unchanged", "tracked.txt")
    else:
        _git(ctx.dev, "checkout", "-b", "other")
    before = _full_snapshot(ctx.dev)
    result = sync_integrate.integrate(allow_merge=False)
    assert not result["ok"]
    assert _full_snapshot(ctx.dev) == before


def test_linked_canonical_explicit_integration_refreshes_pinned_tracking(local_sync, monkeypatch):
    ctx = local_sync
    fresh = _advance_external(ctx)
    _git(ctx.dev, "checkout", "-b", "other")
    linked = ctx.root / "actual-linked-canonical"
    _git(ctx.dev, "worktree", "add", str(linked), "integration/windows-canonical")
    monkeypatch.setenv("ELYSIA_DEV_ROOT", str(linked))
    before = _full_snapshot(linked)
    result = sync_check.build_status(do_fetch=True)
    assert result["github_sha"] == fresh and result["behind"] is None
    assert _full_snapshot(linked) == before
    integrated = sync_integrate.integrate(allow_merge=False)
    assert integrated["ok"] and integrated["after"] == fresh, integrated
    assert _git(ctx.dev, "rev-parse", "HEAD") == ctx.sha
    assert _git(linked, "rev-parse", "refs/remotes/origin/integration/windows-canonical") == fresh


@pytest.mark.parametrize("shape", ["duplicate", "wrong_ref", "invalid_sha", "zero", "empty"])
def test_remote_query_rejects_ambiguous_or_invalid_advertisement(local_sync, monkeypatch, shape):
    ctx = local_sync
    ref = "refs/heads/integration/windows-canonical"
    valid = ctx.sha + "\t" + ref + "\n"
    invalid = {"duplicate": valid + valid, "wrong_ref": valid.replace(ref, "refs/heads/other"),
               "invalid_sha": valid.replace(ctx.sha, "not-a-sha"), "zero": valid.replace(ctx.sha, "0"*40),
               "empty": ""}[shape]
    original = gitutil.run_git
    def query(root, args, **kwargs):
        if "ls-remote" in args:
            return SimpleNamespace(stdout=invalid, returncode=0)
        return original(root, args, **kwargs)
    monkeypatch.setattr(gitutil, "run_git", query)
    before = _full_snapshot(ctx.dev)
    result = sync_check.build_status(do_fetch=True)
    assert result["fetch_attempted"] and not result["fetch_ok"]
    assert result["github_sha"] is None and result["last_successful_check_utc"] == PREVIOUS_CHECK
    assert _full_snapshot(ctx.dev) == before


@pytest.mark.parametrize("kind", ["inside_dev", "temp_link", "report_link"])
def test_separate_state_destination_does_not_write_into_dev(local_sync, monkeypatch, capsys, kind):
    from tools.windows_sync import status_report
    ctx = local_sync
    tracked = ctx.dev / "tracked.txt"
    if kind == "inside_dev":
        monkeypatch.setenv("ELYSIA_SYNC_STATE_ROOT", str(ctx.dev / "should-not-be-created"))
    else:
        target = ctx.state / ("sync_status.json.tmp" if kind == "temp_link" else "report.txt")
        try:
            target.symlink_to(tracked)
        except OSError:
            pytest.skip("host cannot create symlink fixture")
    before = _full_snapshot(ctx.dev)
    assert status_report.main(["--fetch", "--write"]) == 2
    capsys.readouterr()
    assert _full_snapshot(ctx.dev) == before


def test_explicit_integration_ignores_configured_destination_refspec(local_sync):
    ctx = local_sync
    fresh = _advance_external(ctx)
    _git(ctx.dev, "config", "--replace-all", "remote.origin.fetch",
         "+refs/heads/integration/windows-canonical:refs/heads/unrelated")
    _git(ctx.dev, "branch", "unrelated", ctx.sha)
    raw_before = _git_file(ctx.dev, "refs/heads/unrelated").read_bytes()
    fetch_head = _git_file(ctx.dev, "FETCH_HEAD")
    fetch_head.write_bytes(b"synthetic prior FETCH_HEAD\n")
    result = sync_integrate.integrate(allow_merge=False)
    assert result["ok"] and result["after"] == fresh, result
    assert _git_file(ctx.dev, "refs/heads/unrelated").read_bytes() == raw_before
    assert fetch_head.read_bytes() == b"synthetic prior FETCH_HEAD\n"


def test_explicit_noop_refreshes_missing_tracking_ref(local_sync):
    ctx = local_sync
    ref = "refs/remotes/origin/integration/windows-canonical"
    _git(ctx.dev, "update-ref", "-d", ref)
    status = sync_check.build_status(do_fetch=True)
    assert status["synchronization_status"] == "synchronized"
    assert _resolve_ref(ctx.dev, ref) is None
    result = sync_integrate.integrate(allow_merge=False)
    assert result["ok"] and result["action"] == "noop_already_up_to_date", result
    assert result["after"] == ctx.sha == _resolve_ref(ctx.dev, ref)


def test_explicit_diverged_merge_requires_flag_and_exact_parents(local_sync):
    ctx = local_sync
    fresh = _advance_external(ctx)
    (ctx.dev / "local-only.txt").write_text("local change", encoding="utf-8")
    _git(ctx.dev, "add", "local-only.txt")
    _git(ctx.dev, "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
         "commit", "-m", "local divergence")
    local = _git(ctx.dev, "rev-parse", "HEAD")
    ref = "refs/remotes/origin/integration/windows-canonical"
    refused = sync_integrate.integrate(allow_merge=False)
    assert not refused["ok"]
    assert _resolve_ref(ctx.dev, ref) == ctx.sha and _git(ctx.dev, "rev-parse", "HEAD") == local
    _git(ctx.dev, "config", "user.name", "Synthetic")
    _git(ctx.dev, "config", "user.email", "synthetic@example.invalid")
    result = sync_integrate.integrate(allow_merge=True)
    assert result["ok"] and result["action"] == "merge", result
    assert _git(ctx.dev, "rev-parse", "HEAD^1") == local
    assert _git(ctx.dev, "rev-parse", "HEAD^2") == fresh
    assert _resolve_ref(ctx.dev, ref) == fresh


def test_explicit_remote_moving_after_pinned_fetch_refuses_before_tracking_write(local_sync, monkeypatch):
    ctx = local_sync
    fresh = _advance_external(ctx)
    ref = "refs/remotes/origin/integration/windows-canonical"
    original = gitutil.run_git
    moved = []
    def move_after_fetch(root, args, **kw):
        result = original(root, args, **kw)
        if "fetch" in args and root == ctx.dev:
            assert fresh in args
            _git(ctx.remote, "update-ref", "refs/heads/integration/windows-canonical", ctx.sha)
            moved.append(True)
        return result
    monkeypatch.setattr(gitutil, "run_git", move_after_fetch)
    result = sync_integrate.integrate(allow_merge=False)
    assert moved and not result["ok"]
    assert _resolve_ref(ctx.dev, ref) == ctx.sha
    assert _git(ctx.dev, "rev-parse", "HEAD") == ctx.sha
    assert (ctx.dev / "tracked.txt").read_text(encoding="utf-8") == "synthetic initial"


def test_configured_filter_and_fsmonitor_do_not_execute_during_passive_status(local_sync):
    ctx = local_sync
    canary = ctx.root / "not-created"
    # No external command should execute: active clean filters are refused
    # and filesystem monitoring is disabled.
    # Add attributes before configuring the driver.
    (ctx.dev / ".gitattributes").write_text("tracked.txt filter=synthetic\n", encoding="utf-8")
    _git(ctx.dev, "config", "filter.synthetic.clean", f"touch {canary}")
    _git(ctx.dev, "config", "core.fsmonitor", f"touch {canary}")
    before = _full_snapshot(ctx.dev)
    result = sync_check.build_status(do_fetch=True)
    assert result["synchronization_status"] == "blocked"
    assert _full_snapshot(ctx.dev) == before and not canary.exists()



def test_unused_configured_filter_does_not_block_normal_integration(local_sync):
    ctx = local_sync
    fresh = _advance_external(ctx)
    # Git for Windows often has globally configured but unused LFS filters.
    _git(ctx.dev, "config", "filter.synthetic.clean", "nonexistent-test-filter")
    _git(ctx.dev, "config", "filter.synthetic.process", "nonexistent-test-filter")
    _git(ctx.dev, "config", "filter.synthetic.smudge", "nonexistent-test-filter")
    status = sync_check.build_status(do_fetch=True)
    assert status["fetch_ok"] and status["github_sha"] == fresh
    integrated = sync_integrate.integrate(allow_merge=False)
    assert integrated["ok"] and integrated["after"] == fresh, integrated


# Split-index reads can change mtime even when all file bytes stay unchanged.
# Use actual Git fixtures, fixed old mtime, both metadata and byte snapshots,
# and trace the implementation's Git commands (not the fixture commands).
def _split_fixture(root, outside, kind):
    import os
    from pathlib import Path
    _git(root, "update-index", "--split-index")
    own = Path(_git(root, "rev-parse", "--absolute-git-dir"))
    shared = list(own.glob("sharedindex.*"))
    assert len(shared) == 1, shared
    index = shared[0]
    target = index
    if kind != "ordinary":
        outside.write_bytes(index.read_bytes())
        index.unlink()
        try:
            if kind == "symlink":
                index.symlink_to(outside)
            else:
                os.link(outside, index)
        except OSError:
            pytest.skip("host cannot create redirected shared-index fixture")
        target = outside
    os.utime(target, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    return target


def _mtime_snapshot(root):
    from pathlib import Path
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    def tree(base):
        return {p.relative_to(base).as_posix(): p.lstat().st_mtime_ns
                for p in base.rglob("*")}
    return tree(common), tree(root)


def _trace_index_calls(monkeypatch):
    calls = []
    original = gitutil.run_git
    def trace(root, args, **kwargs):
        calls.append((root, tuple(args)))
        return original(root, args, **kwargs)
    monkeypatch.setattr(gitutil, "run_git", trace)
    return calls


def _no_index_calls(calls, root):
    forbidden = {"ls-files", "status", "check-attr", "update-index", "fetch", "update-ref", "merge"}
    assert not [args for actual, args in calls if actual == root and
                (forbidden.intersection(args) or "--verify" in args)], calls


@pytest.mark.parametrize("fetch", [True, False])
@pytest.mark.parametrize("kind", ["ordinary", "symlink", "hardlink"])
def test_split_index_metadata_passive_refused_before_read(local_sync, monkeypatch, fetch, kind):
    ctx = local_sync
    fresh = _advance_external(ctx)
    target = _split_fixture(ctx.dev, ctx.root / "outside-shared-index", kind)
    before_bytes = _full_snapshot(ctx.dev)
    before_mtime = _mtime_snapshot(ctx.dev)
    target_before = target.read_bytes(), target.stat().st_mtime_ns
    calls = _trace_index_calls(monkeypatch)
    result = sync_check.build_status(do_fetch=fetch)
    assert (target.read_bytes(), target.stat().st_mtime_ns) == target_before
    assert _mtime_snapshot(ctx.dev) == before_mtime
    assert _full_snapshot(ctx.dev) == before_bytes
    assert gitutil.run_git(ctx.dev, ["cat-file", "-t", fresh], check=False).returncode != 0
    _no_index_calls(calls, ctx.dev)
    assert result["synchronization_status"] == "blocked"
    assert result["github_sha"] is result["local_development_sha"] is None
    assert not result["fetch_attempted"] and not result["fetch_ok"]
    assert result["last_successful_check_utc"] == PREVIOUS_CHECK
    assert any("index metadata" in message for message in result["errors"])
    assert json.loads((ctx.state / "sync_status.json").read_text(encoding="utf-8")) == result


@pytest.mark.parametrize("kind", ["ordinary", "symlink", "hardlink"])
def test_split_index_metadata_explicit_refused_before_read(local_sync, monkeypatch, kind):
    ctx = local_sync
    fresh = _advance_external(ctx)
    target = _split_fixture(ctx.dev, ctx.root / "outside-shared-index", kind)
    before_bytes = _full_snapshot(ctx.dev)
    before_mtime = _mtime_snapshot(ctx.dev)
    target_before = target.read_bytes(), target.stat().st_mtime_ns
    calls = _trace_index_calls(monkeypatch)
    result = sync_integrate.integrate(allow_merge=False)
    assert (target.read_bytes(), target.stat().st_mtime_ns) == target_before
    assert _mtime_snapshot(ctx.dev) == before_mtime
    assert _full_snapshot(ctx.dev) == before_bytes
    assert gitutil.run_git(ctx.dev, ["cat-file", "-t", fresh], check=False).returncode != 0
    _no_index_calls(calls, ctx.dev)
    assert not result["ok"] and result["phase"] == "admission"
    assert result["before"] is result["after"] is None
    assert "index metadata" in result["error"]
    assert not (ctx.state / "last_integrate.json").exists()


@pytest.mark.parametrize("fetch", [True, False])
def test_linked_dev_split_index_refusal(local_sync, monkeypatch, fetch):
    ctx = local_sync
    _git(ctx.dev, "checkout", "-b", "other")
    linked = ctx.root / "linked-canonical"
    _git(ctx.dev, "worktree", "add", str(linked), "integration/windows-canonical")
    monkeypatch.setenv("ELYSIA_DEV_ROOT", str(linked))
    target = _split_fixture(linked, ctx.root / "outside-linked-index", "ordinary")
    before = _full_snapshot(linked), _mtime_snapshot(linked)
    target_before = target.read_bytes(), target.stat().st_mtime_ns
    calls = _trace_index_calls(monkeypatch)
    status = sync_check.build_status(do_fetch=fetch)
    integrated = sync_integrate.integrate(allow_merge=False)
    assert not integrated["ok"] and status["synchronization_status"] == "blocked"
    assert (target.read_bytes(), target.stat().st_mtime_ns) == target_before
    assert (_full_snapshot(linked), _mtime_snapshot(linked)) == before
    _no_index_calls(calls, linked)


@pytest.mark.parametrize("fetch", [True, False])
@pytest.mark.parametrize("kind", ["ordinary", "symlink", "hardlink"])
def test_linked_release_split_index_is_not_marker_fallback(local_sync, monkeypatch, fetch, kind):
    ctx = local_sync
    # A matching legacy marker must not conceal unsafe checkout metadata.
    (ctx.release / "RELEASE_SHA.txt").write_text(ctx.sha, encoding="utf-8")
    target = _split_fixture(ctx.release, ctx.root / "outside-release-index", kind)
    before = _full_snapshot(ctx.release), _mtime_snapshot(ctx.release)
    target_before = target.read_bytes(), target.stat().st_mtime_ns
    calls = _trace_index_calls(monkeypatch)
    status = sync_check.build_status(do_fetch=fetch)
    assert (target.read_bytes(), target.stat().st_mtime_ns) == target_before
    assert (_full_snapshot(ctx.release), _mtime_snapshot(ctx.release)) == before
    _no_index_calls(calls, ctx.release)
    assert status["installed_release_source_sha"] is None
    assert status["release_source_evidence"] == "git_checkout_index_unsupported"
    assert status["release_verification_status"] == "release_source_index_unsupported"
    assert status["pending_updates"]
    assert status["last_successful_check_utc"] == PREVIOUS_CHECK
    assert status["synchronization_status"] == ("synchronized" if fetch else "cached_sha_match_unverified")


@pytest.mark.parametrize("kind", ["stale", "dangling", "directory", "configured"])
def test_ambiguous_sharedindex_metadata_refused_without_index_read(local_sync, monkeypatch, kind):
    ctx = local_sync
    entry = ctx.dev / ".git" / "sharedindex.invalid"
    if kind == "stale":
        entry.write_bytes(b"synthetic malformed stale shared index")
    elif kind == "dangling":
        try:
            entry.symlink_to(ctx.root / "missing-shared-index")
        except OSError:
            pytest.skip("host cannot create dangling symlink fixture")
    elif kind == "directory":
        entry.mkdir()
    else:
        _git(ctx.dev, "config", "core.splitIndex", "true")
    before = _full_snapshot(ctx.dev), _mtime_snapshot(ctx.dev)
    calls = _trace_index_calls(monkeypatch)
    result = sync_check.build_status(do_fetch=False)
    assert result["synchronization_status"] == "blocked"
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    _no_index_calls(calls, ctx.dev)
    assert (_full_snapshot(ctx.dev), _mtime_snapshot(ctx.dev)) == before


def test_linked_dev_checks_common_sharedindex_before_index_reads(local_sync, monkeypatch):
    ctx = local_sync
    _git(ctx.dev, "checkout", "-b", "other")
    linked = ctx.root / "linked-canonical"
    _git(ctx.dev, "worktree", "add", str(linked), "integration/windows-canonical")
    monkeypatch.setenv("ELYSIA_DEV_ROOT", str(linked))
    # Ordinary linked index, stale sharedindex in shared common directory.
    entry = ctx.dev / ".git" / "sharedindex.stale"
    entry.write_bytes(b"stale")
    before = _full_snapshot(linked), _mtime_snapshot(linked)
    calls = _trace_index_calls(monkeypatch)
    result = sync_check.build_status(do_fetch=True)
    assert result["synchronization_status"] == "blocked"
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    _no_index_calls(calls, linked)
    assert (_full_snapshot(linked), _mtime_snapshot(linked)) == before


def test_unreadable_metadata_directory_refuses_before_index_reads(local_sync, monkeypatch):
    from pathlib import Path
    ctx = local_sync
    original = Path.iterdir
    def inaccessible(path):
        if path == ctx.dev / ".git":
            raise PermissionError("synthetic metadata directory unavailable")
        return original(path)
    calls = _trace_index_calls(monkeypatch)
    monkeypatch.setattr(Path, "iterdir", inaccessible)
    status = sync_check.build_status(do_fetch=True)
    assert status["synchronization_status"] == "blocked"
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    _no_index_calls(calls, ctx.dev)


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_redirected_ordinary_index_refused_before_read(local_sync, monkeypatch, kind):
    import os
    ctx = local_sync
    index = ctx.dev / ".git" / "index"
    outside = ctx.root / "outside-ordinary-index"
    outside.write_bytes(index.read_bytes())
    index.unlink()
    try:
        if kind == "symlink":
            index.symlink_to(outside)
        else:
            os.link(outside, index)
    except OSError:
        pytest.skip("host cannot create redirected index fixture")
    before = _full_snapshot(ctx.dev), _mtime_snapshot(ctx.dev)
    target_before = outside.read_bytes(), outside.stat().st_mtime_ns
    calls = _trace_index_calls(monkeypatch)
    result = sync_check.build_status(do_fetch=False)
    assert result["synchronization_status"] == "blocked"
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    _no_index_calls(calls, ctx.dev)
    assert (_full_snapshot(ctx.dev), _mtime_snapshot(ctx.dev)) == before
    assert (outside.read_bytes(), outside.stat().st_mtime_ns) == target_before


@pytest.mark.parametrize("version", [2, 3, 4])
def test_split_link_without_sharedindex_is_refused_before_git_index_read(local_sync, monkeypatch, version):
    ctx = local_sync
    _git(ctx.dev, "update-index", "--index-version", str(version))
    shared = _split_fixture(ctx.dev, ctx.root / "unused-shared-index", "ordinary")
    # The raw index still carries a link extension, but Git cannot find the
    # shared file. Admission must not invoke index-reading Git to find out.
    shared.unlink()
    before = _full_snapshot(ctx.dev), _mtime_snapshot(ctx.dev)
    calls = _trace_index_calls(monkeypatch)
    result = sync_check.build_status(do_fetch=True)
    assert result["synchronization_status"] == "blocked"
    assert not sync_integrate.integrate(allow_merge=False)["ok"]
    _no_index_calls(calls, ctx.dev)
    assert (_full_snapshot(ctx.dev), _mtime_snapshot(ctx.dev)) == before


@pytest.mark.parametrize("version", [2, 3, 4])
def test_ordinary_index_versions_admitted_without_mtime_write(local_sync, monkeypatch, version):
    import struct
    ctx = local_sync
    # Multiple similarly named paths ensure real version-4 prefix compression.
    for name in ("link-alpha.txt", "link-beta.txt", "link-beta-more.txt"):
        (ctx.dev / name).write_text("synthetic", encoding="utf-8")
    _git(ctx.dev, "add", "link-alpha.txt", "link-beta.txt", "link-beta-more.txt")
    _git(ctx.dev, "-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid",
         "commit", "-m", "ordinary index paths")
    _git(ctx.dev, "push", "origin", "HEAD:refs/heads/integration/windows-canonical")
    _git(ctx.dev, "update-index", "--index-version", str(version))
    # Git may choose v2 for a v3 request without extended flags; check actual
    # stored version rather than pretending an ordinary v3 file was written.
    actual_version = struct.unpack(">I", (ctx.dev / ".git" / "index").read_bytes()[4:8])[0]
    assert actual_version == version or (version == 3 and actual_version == 2)
    before = _full_snapshot(ctx.dev), _mtime_snapshot(ctx.dev)
    fresh = sync_check.build_status(do_fetch=True)
    cached = sync_check.build_status(do_fetch=False)
    assert fresh["synchronization_status"] == "synchronized"
    assert cached["synchronization_status"] == "cached_sha_match_unverified"
    assert (_full_snapshot(ctx.dev), _mtime_snapshot(ctx.dev)) == before
