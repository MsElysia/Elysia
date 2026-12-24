#!/usr/bin/env python3
"""Fetch GitHub and record sync status. Never mutates local commits or worktrees."""
from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent.parent))

from tools.windows_sync import gitutil
from tools.windows_sync.paths import (
    CANONICAL_BRANCH,
    REMOTE_NAME,
    OPERATIONAL_DATA_ROOT,
    PRESERVED_PILOT_DATA,
    PRESERVED_PILOT_ROOT,
    dev_root,
    load_json,
    release_root,
    save_json,
    status_path,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _own_worktree(root: Path) -> tuple[str, str | None, bool]:
    """Read the actual worktree rooted here, including linked worktrees.

    Ignore ambient GIT_* overrides for every status command. Explicitly
    include untracked files even if repository status configuration hides them.
    """
    if not root.is_dir() or not (root / ".git").exists():
        raise gitutil.GitError("not an own Git checkout")
    top = gitutil.run_git(root, ["rev-parse", "--show-toplevel"],
                          isolated_env=True).stdout.strip()
    if not top or Path(top).resolve() != root.resolve():
        raise gitutil.GitError("not the root of its Git checkout")
    sha = gitutil.rev_parse(root, "HEAD^{commit}", isolated_env=True)
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise gitutil.GitError("invalid committed HEAD")
    branch = gitutil.run_git(root, ["branch", "--show-current"],
                             isolated_env=True).stdout.strip() or None
    porcelain = gitutil.run_git(
        root, ["status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"],
        isolated_env=True,
    ).stdout
    return sha, branch, bool(porcelain.strip())


def _fetch_tracking_ref(root: Path) -> None:
    # Fetch the intended branch explicitly. A successful generic fetch may
    # leave this tracking ref stale if origin's configured refspec excludes it.
    # The plus applies ONLY to the remote-tracking ref (not a local branch).
    refspec = f"+refs/heads/{CANONICAL_BRANCH}:refs/remotes/{REMOTE_NAME}/{CANONICAL_BRANCH}"
    gitutil.run_git(
        root, ["fetch", "--prune", "--no-tags", "--no-recurse-submodules",
               "--refmap=", REMOTE_NAME, refspec],
        timeout=180.0, isolated_env=True,
    )


def _tracking_sha(root: Path) -> str | None:
    ref = f"refs/remotes/{REMOTE_NAME}/{CANONICAL_BRANCH}"
    result = gitutil.run_git(root, ["rev-parse", "--verify", f"{ref}^{{commit}}"],
                             check=False, isolated_env=True)
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise gitutil.GitError("invalid canonical tracking ref")
    return sha


def _history_counts(root: Path, local: str, remote: str) -> tuple[int, int]:
    counts = []
    for revision_range in (f"{remote}..{local}", f"{local}..{remote}"):
        result = gitutil.run_git(root, ["rev-list", "--count", revision_range],
                                 isolated_env=True)
        raw = result.stdout.strip()
        if not re.fullmatch(r"[0-9]+", raw):
            raise gitutil.GitError("invalid revision count")
        counts.append(int(raw))
    return counts[0], counts[1]


def read_release_identity(root: Path) -> tuple[str | None, str, bool | None]:
    """Read source checkout identity, never claim this proves a live process.

    A RELEASE_SHA.txt marker may assist legacy diagnostics, but is not trusted
    as Git provenance. Unreadable/corrupt sources are explicitly unverified.
    """
    try:
        if not root.exists():
            return None, "missing", None
        if not root.is_dir():
            return None, "unavailable", None
        sha, _, dirty = _own_worktree(root)
        return sha, "git_checkout", dirty
    except (gitutil.GitError, OSError, ValueError):
        pass
    marker = root / "RELEASE_SHA.txt"
    try:
        sha = marker.read_text(encoding="utf-8").strip().lower()
    except UnicodeError:
        return None, "invalid_marker", None
    except OSError:
        return None, "unavailable", None
    if re.fullmatch(r"[0-9a-f]{40}", sha):
        return sha, "marker_unverified", None
    return None, "invalid_marker", None


def read_release_sha(root: Path) -> str | None:
    """Compatibility API: this is installed *source*, not the running process."""
    return read_release_identity(root)[0]


def build_status(*, do_fetch: bool) -> dict:
    dev = dev_root()
    release = release_root()
    now = utc_now()
    status: dict = {
        "schema": "elysia.windows_sync.v1",
        "checked_at_utc": now,
        "canonical_branch": CANONICAL_BRANCH,
        "github_repo": "MsElysia/Elysia",
        "dev_root": str(dev),
        "release_root": str(release),
        "operational_data_root": str(OPERATIONAL_DATA_ROOT),
        "preserved_pilot_root": str(PRESERVED_PILOT_ROOT),
        "preserved_pilot_data": str(PRESERVED_PILOT_DATA),
        "fetch_requested": do_fetch,
        "fetch_attempted": False,
        "fetch_ok": False,
        "fetch_error": None,
        "github_sha": None,
        "github_sha_evidence": "unavailable",
        "local_development_sha": None,
        # installed_runtime_sha is a deprecated compatibility alias for
        # installed_release_source_sha. Neither identifies a running process.
        "installed_runtime_sha": None,
        "installed_release_source_sha": None,
        "release_source_evidence": "unknown",
        "release_source_dirty": None,
        "running_runtime_sha": None,
        "running_runtime_verification": "not_checked",
        "dev_branch": None,
        "dev_dirty": None,
        "ahead": None,
        "behind": None,
        "divergence": "unknown",
        # Legacy attention flag: behind, unknown comparison or release
        # source needing attention. It is not proof of remote commits.
        "pending_updates": False,
        "remote_updates_pending": None,
        "synchronization_status": "unknown",
        "release_verification_status": "unknown",
        "release_verification_scope": "git_head_or_release_marker_comparison_only",
        "operational_verification": {
            "installed_launcher_startup": "not_tested_by_this_check",
            "application_restart_and_memory_recovery": "not_tested_by_this_check",
            "restorable_operational_backup": "not_tested_by_this_check",
        },
        "last_successful_check_utc": None,
        "notes": [],
        "errors": [],
    }

    try:
        prev = load_json(status_path())
    except (OSError, UnicodeError):
        prev = {}
    if isinstance(prev, dict):
        status["last_successful_check_utc"] = prev.get("last_successful_check_utc")

    if not dev.is_dir():
        status["errors"].append(f"dev_root missing: {dev}")
        status["synchronization_status"] = "blocked"
        status["pending_updates"] = True
        save_json(status_path(), status)
        return status

    try:
        local_sha, branch, dev_dirty = _own_worktree(dev)
        status["local_development_sha"] = local_sha
        status["dev_branch"] = branch
        status["dev_dirty"] = dev_dirty
        if dev_dirty:
            status["notes"].append("dev worktree has uncommitted changes; integrate will refuse auto-merge")
    except (gitutil.GitError, OSError, ValueError):
        status["errors"].append("dev identity unavailable: own committed Git checkout required")
        status["synchronization_status"] = "blocked"
        status["pending_updates"] = True
        save_json(status_path(), status)
        return status

    if do_fetch:
        status["fetch_attempted"] = True
        try:
            _fetch_tracking_ref(dev)
        except (gitutil.GitError, OSError, ValueError):
            # Git diagnostics may contain remote credentials or paths.
            status["fetch_error"] = "canonical branch fetch failed"
            status["errors"].append(status["fetch_error"])
            status["synchronization_status"] = "degraded"
            status["pending_updates"] = True
            save_json(status_path(), status)
            return status
    else:
        # Without fetch, origin/* is only the locally cached tracking ref.
        # Do not mark the latest remote check as successful.
        status["notes"].append("fetch skipped; GitHub SHA is cached and not freshly verified")

    try:
        remote_sha = _tracking_sha(dev)
        if remote_sha is not None and not re.fullmatch(r"[0-9a-f]{40}", remote_sha):
            raise gitutil.GitError("invalid tracking ref")
    except (gitutil.GitError, OSError, ValueError):
        if do_fetch:
            status["fetch_error"] = "canonical tracking ref not established"
        status["errors"].append("cannot read canonical tracking ref")
        status["synchronization_status"] = "degraded"
        status["pending_updates"] = True
        save_json(status_path(), status)
        return status
    status["github_sha"] = remote_sha
    if remote_sha is None:
        if do_fetch:
            status["fetch_error"] = "canonical tracking ref not established"
        status["notes"].append("canonical tracking ref unavailable; remote comparison not established")
        status["errors"].append("cannot establish canonical tracking ref")
        status["pending_updates"] = True
        status["synchronization_status"] = "degraded"
    else:
        status["fetch_ok"] = do_fetch
        status["github_sha_evidence"] = "fetched_tracking_ref" if do_fetch else "cached_tracking_ref"
        if do_fetch:
            status["notes"].append("Fetched configured origin canonical branch; remote identity not independently verified")
        try:
            ahead, behind = _history_counts(dev, local_sha, remote_sha)
        except (gitutil.GitError, OSError, ValueError):
            ahead, behind = -1, -1
        if ahead < 0 or behind < 0:
            # Failed comparison is unknown, not divergence. Unknown is
            # not divergence, and must never be reported as verified parity.
            status["divergence"] = "unknown"
            status["pending_updates"] = True
            status["synchronization_status"] = "degraded"
            status["errors"].append("cannot compare local and remote commit history")
        else:
            status["ahead"], status["behind"] = ahead, behind
            if do_fetch:
                status["remote_updates_pending"] = behind > 0
        if ahead < 0 or behind < 0:
            pass
        elif ahead == 0 and behind == 0:
            status["divergence"] = "identical"
            status["pending_updates"] = False
            if dev_dirty:
                status["synchronization_status"] = "local_uncommitted_changes"
                status["notes"].append(
                    "Commit IDs match, but uncommitted development changes are not on GitHub"
                )
            elif not do_fetch:
                status["synchronization_status"] = "cached_sha_match_unverified"
            else:
                status["synchronization_status"] = "synchronized"
        elif ahead > 0 and behind == 0:
            status["divergence"] = "local_ahead"
            status["pending_updates"] = False
            status["synchronization_status"] = "local_ahead_unpushed"
        elif ahead == 0 and behind > 0:
            status["divergence"] = "remote_ahead"
            status["pending_updates"] = True
            status["synchronization_status"] = "updates_available"
        else:
            status["divergence"] = "diverged"
            status["pending_updates"] = behind > 0
            status["synchronization_status"] = "diverged"

    release_sha, release_evidence, release_dirty = read_release_identity(release)
    status["installed_release_source_sha"] = release_sha
    status["installed_runtime_sha"] = release_sha  # legacy alias; not a live PID
    status["release_source_evidence"] = release_evidence
    status["release_source_dirty"] = release_dirty
    # A checked-out SHA, even with clean Git status, cannot prove that the
    # launched process is using that tree or still alive.
    status["notes"].append(
        "Release SHA is source checkout identity only; active process was not verified"
    )
    if release_sha is None:
        status["release_verification_status"] = (
            "not_installed" if release_evidence == "missing" else "release_source_unavailable"
        )
        status["pending_updates"] = True
    elif release_evidence != "git_checkout":
        status["release_verification_status"] = "release_source_unverified_marker"
        status["pending_updates"] = True
    elif release_dirty:
        status["release_verification_status"] = "release_source_dirty"
        status["pending_updates"] = True
    elif remote_sha and release_sha == remote_sha and status["divergence"] == "identical":
        if dev_dirty:
            status["release_verification_status"] = "source_sha_matches_but_dev_dirty"
        elif not do_fetch:
            status["release_verification_status"] = "source_sha_matches_cached_remote"
        else:
            status["release_verification_status"] = "matches_github_and_dev"
    elif release_sha == status["local_development_sha"]:
        status["release_verification_status"] = (
            "source_sha_matches_but_dev_dirty" if dev_dirty else "matches_dev"
        )
        if status.get("behind"):
            status["notes"].append("release matches local tip, but local is behind the remote tracking reference")
    else:
        status["release_verification_status"] = "stale_or_mismatch"
        status["pending_updates"] = True

    if not status["errors"] and do_fetch and status["fetch_ok"]:
        status["last_successful_check_utc"] = utc_now()

    save_json(status_path(), status)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Elysia Windows sync check (fetch + status)")
    parser.add_argument("--no-fetch", action="store_true", help="Record status without network fetch")
    parser.add_argument("--json", action="store_true", help="Print full JSON status")
    args = parser.parse_args(argv)
    status = build_status(do_fetch=not args.no_fetch)
    if args.json:
        import json

        print(json.dumps(status, indent=2))
    else:
        print(f"synchronization_status: {status['synchronization_status']}")
        print(f"github_sha:             {status['github_sha']}")
        print(f"github_sha_evidence:    {status['github_sha_evidence']}")
        print(f"fetch_attempted:        {status['fetch_attempted']}")
        print(f"fetch_ok:               {status['fetch_ok']}")
        print(f"local_development_sha:  {status['local_development_sha']}")
        print(f"installed_release_source_sha: {status['installed_release_source_sha']}")
        print(f"installed_runtime_sha:  {status['installed_runtime_sha']} (legacy source alias)")
        print(f"release_source_evidence: {status['release_source_evidence']}")
        print(f"release_source_dirty:   {status['release_source_dirty']}")
        print("running_runtime_sha:    NOT VERIFIED")
        print(f"pending_updates:        {status['pending_updates']} (update or evidence attention)")
        print(f"remote_updates_pending: {status['remote_updates_pending']} (fresh comparison only)")
        print(f"release_code_sha_status:{status['release_verification_status']}")
        print(f"release_verification:   {status['release_verification_status']}")  # legacy label
        print("release_check_scope:    Git SHA or release marker comparison only")
        print("NOT TESTED HERE: installed app startup; application restart/memory recovery;")
        print("                 restorable operational-data backup")
        print(f"last_successful_check:  {status['last_successful_check_utc']}")
        for note in status.get("notes") or []:
            print(f"note: {note}")
        for err in status.get("errors") or []:
            print(f"error: {err}", file=sys.stderr)
    return 0 if not status.get("errors") else 2


if __name__ == "__main__":
    raise SystemExit(main())
