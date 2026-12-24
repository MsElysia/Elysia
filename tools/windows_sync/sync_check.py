#!/usr/bin/env python3
"""Fetch GitHub and record sync status. Never mutates local commits or worktrees."""
from __future__ import annotations

import argparse
import re
import stat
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
        root, ["--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"],
        isolated_env=True,
    ).stdout
    return sha, branch, bool(porcelain.strip())


def _index_masked(root: Path) -> bool:
    """Read index flags without changing them. Git status can hide these paths."""
    raw = gitutil.run_git(root, ["ls-files", "-v", "-z"], isolated_env=True).stdout
    return any(entry[:1] == "S" or entry[:1].islower()
               for entry in raw.split("\0") if entry)


def _tracking_ref() -> str:
    return f"refs/remotes/{REMOTE_NAME}/{CANONICAL_BRANCH}"


def _tracking_sha(root: Path) -> str | None:
    ref = _tracking_ref()
    # Do not follow a symbolic tracking ref, even when it resolves to a commit.
    symbolic = gitutil.run_git(root, ["symbolic-ref", "--quiet", "--no-recurse", ref],
                               check=False, isolated_env=True)
    if symbolic.returncode != 1:
        raise gitutil.GitError("canonical tracking ref is symbolic or unavailable")
    result = gitutil.run_git(root, ["rev-parse", "--verify", ref],
                             check=False, isolated_env=True)
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise gitutil.GitError("invalid canonical tracking ref")
    # Tracking refs must identify commits directly, not peeled tag/blob aliases.
    if gitutil.run_git(root, ["cat-file", "-t", sha], isolated_env=True).stdout.strip() != "commit":
        raise gitutil.GitError("canonical tracking ref is not a commit")
    return sha


# The files backend stores symbolic refs as loose files, including dangling
# refs that for-each-ref omits. Bound all raw observations; unknown storage
# layouts and inaccessible or malformed files are not evidence of safety.
_MAX_REF_ENTRIES = 10000
_MAX_REF_DEPTH = 64
_MAX_REF_BYTES = 4096


def _plain_storage(path: Path, *, directory: bool, missing_ok: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return False
        raise
    # Windows junctions/reparse points also redirect storage. Do not follow
    # these when auditing a verified common directory's children.
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise gitutil.GitError("redirected Git ref storage is unsupported")
    if directory:
        valid = stat.S_ISDIR(info.st_mode)
    else:
        valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid:
        raise gitutil.GitError("unexpected Git ref storage type")
    return True


def _read_small_ref(path: Path) -> bytes:
    _plain_storage(path, directory=False)
    with path.open("rb") as handle:
        raw = handle.read(_MAX_REF_BYTES + 1)
    if len(raw) > _MAX_REF_BYTES:
        raise gitutil.GitError("Git ref storage exceeds audit limit")
    return raw


def _audit_head_file(root: Path, path: Path) -> None:
    raw = _read_small_ref(path)
    if re.fullmatch(rb"[0-9a-f]{40}\r?\n?", raw):
        return  # detached checkout
    match = re.fullmatch(rb"ref: (refs/heads/[^\r\n\x00]+)\r?\n?", raw)
    if not match:
        raise gitutil.GitError("unsupported worktree HEAD reference")
    ref = match[1].decode("utf-8")
    gitutil.run_git(root, ["check-ref-format", ref], isolated_env=True)


def _audit_file_ref_storage(root: Path) -> None:
    """Prove the supported files layout has no loose symbolic local heads.

    Git enumeration alone is insufficient: a dangling branch alias to a
    missing cache comes alive when update-ref creates that cache. The shared
    common directory is authoritative even from a linked worktree. This
    bounded read-only audit is repeated before the write, not a lock against
    arbitrary concurrent filesystem changes.
    """
    backend = gitutil.run_git(root, ["rev-parse", "--show-ref-format"],
                              isolated_env=True).stdout.strip()
    if backend != "files":
        raise gitutil.GitError("Git files ref backend could not be verified")
    common = Path(gitutil.run_git(
        root, ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        isolated_env=True,
    ).stdout.strip())
    if not common.is_absolute() or common.resolve(strict=True) != common:
        raise gitutil.GitError("Git common directory could not be verified")
    _plain_storage(common, directory=True)
    heads = common / "refs" / "heads"
    tracking = common / _tracking_ref()
    for ref, expected in (("refs/heads", heads), (_tracking_ref(), tracking)):
        actual = Path(gitutil.run_git(
            root, ["rev-parse", "--path-format=absolute", "--git-path", ref],
            isolated_env=True,
        ).stdout.strip())
        if not actual.is_absolute() or actual != expected:
            raise gitutil.GitError("ambiguous shared Git ref storage")
    # Packed refs in this backend are direct object IDs; Git's enumeration
    # below also validates the normal packed-ref view. Reject redirected files.
    _plain_storage(common / "packed-refs", directory=False, missing_ok=True)
    # Verify every parent of the tracking destination without traversing a
    # symlink/junction, even if the direct cache itself does not yet exist.
    parent = common
    for component in Path(_tracking_ref()).parts[:-1]:
        parent = parent / component
        if not _plain_storage(parent, directory=True, missing_ok=True):
            break
    else:
        _plain_storage(tracking, directory=False, missing_ok=True)

    count = 0
    def charge() -> None:
        nonlocal count
        count += 1
        if count > _MAX_REF_ENTRIES:
            raise gitutil.GitError("Git ref storage exceeds audit limit")

    if (_plain_storage(common / "refs", directory=True, missing_ok=True)
            and _plain_storage(heads, directory=True, missing_ok=True)):
        # Walk raw loose files, not resolved refs. Reject *any* symbolic or
        # malformed local branch file, including nested/broken/chain aliases.
        # No file contents or path names are emitted into status diagnostics.
        def visit(directory: Path, depth: int) -> None:
            if depth > _MAX_REF_DEPTH:
                raise gitutil.GitError("Git ref storage exceeds audit depth")
            for entry in directory.iterdir():
                charge()
                mode = entry.lstat().st_mode
                if stat.S_ISDIR(mode):
                    _plain_storage(entry, directory=True)
                    visit(entry, depth + 1)
                else:
                    raw = _read_small_ref(entry)
                    if not re.fullmatch(rb"[0-9a-f]{40}\r?\n?", raw):
                        raise gitutil.GitError("symbolic or malformed loose local branch ref")
                    refname = "refs/heads/" + entry.relative_to(heads).as_posix()
                    gitutil.run_git(root, ["check-ref-format", refname], isolated_env=True)
        visit(heads, 0)

    # A checked-out HEAD in another registered worktree must not acquire an
    # identity through cache creation either. Normal unborn local HEADs and
    # detached Git commits are allowed; local branch aliases were refused above.
    _audit_head_file(root, common / "HEAD")
    linked = common / "worktrees"
    if _plain_storage(linked, directory=True, missing_ok=True):
        for entry in linked.iterdir():
            charge()
            _plain_storage(entry, directory=True)
            _audit_head_file(root, entry / "HEAD")


def _guard_local_heads(root: Path) -> None:
    _audit_file_ref_storage(root)
    # In addition to no destination dereference, refuse checked-out HEADs
    # pointing outside local branches and unusual symbolic local branch aliases.
    head = gitutil.run_git(root, ["symbolic-ref", "--quiet", "--no-recurse", "HEAD"],
                           check=False, isolated_env=True)
    if head.returncode not in (0, 1) or (
        head.returncode == 0 and not head.stdout.strip().startswith("refs/heads/")
    ):
        raise gitutil.GitError("HEAD is not a local branch or detached commit")
    aliases = gitutil.run_git(root, ["for-each-ref", "--format=%(symref)", "refs/heads/"],
                              isolated_env=True).stdout
    if aliases.strip():
        raise gitutil.GitError("symbolic local branch aliases are unsupported")


def _fetch_head_path(root: Path) -> Path:
    git_dir = Path(gitutil.run_git(root, ["rev-parse", "--absolute-git-dir"],
                                   isolated_env=True).stdout.strip())
    path = Path(gitutil.run_git(root, ["rev-parse", "--git-path", "FETCH_HEAD"],
                                isolated_env=True).stdout.strip())
    if not path.is_absolute():
        path = root / path
    if path.parent.resolve() != git_dir.resolve() or path.name != "FETCH_HEAD":
        raise gitutil.GitError("unexpected FETCH_HEAD location")
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise gitutil.GitError("unsafe FETCH_HEAD file")
    return path


def _fetch_tracking_ref(root: Path, old_sha: str | None) -> str:
    """Fetch one source into FETCH_HEAD, then safely refresh the direct cache.

    Never give Git fetch a destination ref. Even an explicit remote-tracking
    destination can be a symbolic alias to a local/checked-out branch.
    No-refmap and no-prune/no-tag switches prohibit opportunistic ref updates.
    The only explicit ref write is no-deref compare-and-swap on the tracking
    ref; if it races with another writer, fail closed rather than follow it.
    """
    _guard_local_heads(root)
    fetch_head = _fetch_head_path(root)
    gitutil.run_git(
        root, ["fetch", "--no-prune", "--no-prune-tags", "--no-tags",
               "--no-recurse-submodules", "--refmap=", "--write-fetch-head",
               REMOTE_NAME, f"refs/heads/{CANONICAL_BRANCH}"],
        timeout=180.0, isolated_env=True,
    )
    # One source, one FETCH_HEAD record; reject missing/mixed observations.
    if _fetch_head_path(root) != fetch_head:
        raise gitutil.GitError("FETCH_HEAD moved")
    rows = fetch_head.read_bytes().splitlines()
    if len(rows) != 1:
        raise gitutil.GitError("canonical fetch evidence is ambiguous")
    parts = rows[0].split(b"\t", 2)
    label = f"branch '{CANONICAL_BRANCH}' of ".encode("utf-8")
    if (len(parts) != 3 or parts[1] not in (b"", b"not-for-merge")
            or not parts[2].startswith(label)
            or not re.fullmatch(rb"[0-9a-f]{40}", parts[0])):
        raise gitutil.GitError("canonical fetch evidence is invalid")
    fresh = parts[0].decode("ascii")
    if gitutil.run_git(root, ["cat-file", "-t", fresh], isolated_env=True).stdout.strip() != "commit":
        raise gitutil.GitError("fetched canonical object is not a commit")
    if _tracking_sha(root) != old_sha:
        raise gitutil.GitError("canonical tracking ref changed during fetch")
    _guard_local_heads(root)
    # --no-deref remains mandatory even after the symbol check: a concurrent
    # symbolic replacement must not cause the write to follow a local branch.
    gitutil.run_git(root, ["update-ref", "--no-deref", _tracking_ref(),
                           fresh, old_sha or "0" * 40], isolated_env=True)
    if _tracking_sha(root) != fresh:
        raise gitutil.GitError("canonical tracking cache not established")
    return fresh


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
        if _index_masked(root):
            return sha, "git_checkout_index_masked", None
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
        "dev_index_masked": None,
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
        "notes": [
            "Git status observes ordinary checkout state only; ignored files and index masking "
            "are not full-byte content attestation; active process was not verified"
        ],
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
        status["dev_index_masked"] = _index_masked(dev)
        if status["dev_index_masked"]:
            status["dev_dirty"] = True if dev_dirty else None
            status["notes"].append("dev index has assume-unchanged or skip-worktree flags; content unverified")
            status["errors"].append("dev index masking prevents a reliable comparison")
            status["synchronization_status"] = "blocked"
            status["pending_updates"] = True
            save_json(status_path(), status)
            return status
        if dev_dirty:
            status["notes"].append("dev worktree has uncommitted changes; integrate will refuse auto-merge")
    except (gitutil.GitError, OSError, ValueError):
        status["errors"].append("dev identity unavailable: own committed Git checkout required")
        status["synchronization_status"] = "blocked"
        status["pending_updates"] = True
        save_json(status_path(), status)
        return status

    # Cache admission precedes any fetch. Never use a symbolic or malformed
    # tracking ref as evidence. Missing direct refs can be safely created.
    try:
        old_sha = _tracking_sha(dev)
    except (gitutil.GitError, OSError, ValueError):
        if do_fetch:
            status["fetch_error"] = "canonical tracking ref unsafe or unavailable"
        status["errors"].append("cannot read canonical tracking ref")
        status["synchronization_status"] = "degraded"
        status["pending_updates"] = True
        save_json(status_path(), status)
        return status

    if do_fetch:
        try:
            _guard_local_heads(dev)
        except (gitutil.GitError, OSError, ValueError):
            status["fetch_error"] = "canonical cache safety check failed (local ref alias or unsupported storage)"
            status["errors"].append(status["fetch_error"])
            status["synchronization_status"] = "degraded"
            status["pending_updates"] = True
            save_json(status_path(), status)
            return status
        status["fetch_attempted"] = True
        try:
            remote_sha = _fetch_tracking_ref(dev, old_sha)
            if (not isinstance(remote_sha, str)
                    or not re.fullmatch(r"[0-9a-f]{40}", remote_sha)
                    or _tracking_sha(dev) != remote_sha):
                raise gitutil.GitError("canonical fetch evidence not established")
        except (gitutil.GitError, OSError, ValueError):
            # Git diagnostics may contain remote credentials or paths.
            status["fetch_error"] = "canonical branch fetch failed"
            status["errors"].append(status["fetch_error"])
            status["synchronization_status"] = "degraded"
            status["pending_updates"] = True
            save_json(status_path(), status)
            return status
    else:
        remote_sha = old_sha
        status["notes"].append("fetch skipped; GitHub SHA is cached and not freshly verified")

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
    elif release_evidence == "git_checkout_index_masked":
        status["release_verification_status"] = "release_source_index_masked_unverified"
        status["pending_updates"] = True
        status["notes"].append("release index has assume-unchanged or skip-worktree flags; content unverified")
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
        print(f"dev_index_masked:       {status['dev_index_masked']}")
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
