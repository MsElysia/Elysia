#!/usr/bin/env python3
"""Integrate remote canonical commits into the development workspace.

Safety:
- Refuses if the worktree is dirty
- Never force-resets
- Fast-forward only by default; --merge allows a non-ff merge commit
- Does not touch release install or operational data
"""
from __future__ import annotations

import argparse
import json
import re
import stat
import tempfile
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent.parent))

from tools.windows_sync import gitutil
from tools.windows_sync.paths import CANONICAL_BRANCH, REMOTE_NAME, dev_root, release_root, save_json
from tools.windows_sync.sync_check import (
    build_status, _read_git, _own_worktree, _index_masked, _observe_remote,
    _history_counts, _tracking_ref, _tracking_sha, _origin_identity, _state_output, status_path,
    _reject_active_filters,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Explicit integration supports ordinary files-backend repositories only.
# Bounded structural admission, not a sandbox against concurrent tampering
# or arbitrary executable Git configuration.
_MAX_STORAGE_ENTRIES = 100_000
_MAX_STORAGE_DEPTH = 64
_MAX_REF_BYTES = 4096


def _plain(path: Path, directory: bool) -> None:
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            or (not stat.S_ISDIR(info.st_mode) if directory else
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
        raise gitutil.GitError("redirected or nonregular integration storage")


def _commit_object(root: Path, sha: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or _read_git(root, ["cat-file", "-t", sha]).stdout.strip() != "commit":
        raise gitutil.GitError("unresolved local commit identity")


def _audit_integration_storage(root: Path) -> None:
    if _read_git(root, ["rev-parse", "--show-ref-format"]).stdout.strip() != "files":
        raise gitutil.GitError("unverified files ref backend")
    common = Path(_read_git(root, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout.strip())
    own = Path(_read_git(root, ["rev-parse", "--absolute-git-dir"]).stdout.strip())
    if (not common.is_absolute() or common.resolve(strict=True) != common
            or not own.is_absolute() or own.resolve(strict=True) != own
            or (own != common and own.parent != common / "worktrees")):
        raise gitutil.GitError("ambiguous integration Git directory")
    # Refuse redirects throughout DEV Git metadata including objects, reflogs,
    # linked metadata, index, config, refs and existing lock files. In particular
    # update-ref --no-deref does not protect a symlinked reflog.
    _plain(common, True)
    _plain(root / ".git", own == common)
    count = 0
    def visit(directory: Path, depth: int) -> None:
        nonlocal count
        if depth > _MAX_STORAGE_DEPTH:
            raise gitutil.GitError("Git storage audit exceeds depth")
        for entry in directory.iterdir():
            count += 1
            if count > _MAX_STORAGE_ENTRIES:
                raise gitutil.GitError("Git storage audit exceeds bound")
            is_dir = stat.S_ISDIR(entry.lstat().st_mode)
            _plain(entry, is_dir)
            if entry.name.endswith(".lock"):
                raise gitutil.GitError("Git storage has an active lock")
            if is_dir:
                visit(entry, depth + 1)
    visit(common, 0)
    # Refuse external object pools, incomplete history and special integration
    # state. No lazy fetch or replacement identities.
    for rel in ("objects/info/alternates", "objects/info/http-alternates",
                "shallow", "info/grafts"):
        if (common / rel).exists():
            raise gitutil.GitError("external or incomplete Git object storage")
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer", "BISECT_START"):
        if (own / marker).exists():
            raise gitutil.GitError("another Git operation is in progress")
    for ref in ("refs/heads", _tracking_ref(), "logs/" + _tracking_ref(),
                "index", "HEAD", "objects"):
        actual = Path(_read_git(root, ["rev-parse", "--path-format=absolute", "--git-path", ref]).stdout.strip())
        expected = (own if ref in ("index", "HEAD") else common) / ref
        if actual != expected:
            raise gitutil.GitError("unexpected Git storage location")
    # Reject partial/promisor repositories, custom merge/filter commands and
    # external worktree settings. Normal transport credentials remain Git's job.
    config = _read_git(root, ["config", "--get-regexp",
        r"^(extensions\.partialclone|remote\..*\.promisor|core\.worktree|merge\..*\.driver)$"], check=False)
    if config.returncode != 1:
        raise gitutil.GitError("unsupported integration repository configuration")
    # The object acquisition itself must not make previously unresolved local
    # heads become valid. Raw loose refs reveal dangling symrefs omitted by Git.
    refs = common / "refs"
    if refs.exists():
        for entry in refs.rglob("*"):
            if entry.is_dir():
                continue
            with entry.open("rb") as handle:
                raw = handle.read(_MAX_REF_BYTES + 1)
            name = entry.relative_to(common).as_posix()
            if name == f"refs/remotes/{REMOTE_NAME}/HEAD":
                # Conventional origin/HEAD alias to an existing remote branch.
                match = re.fullmatch(rb"ref: (refs/remotes/origin/[^\r\n\x00]+)\r?\n?", raw)
                if not match or match[1].decode() == name:
                    raise gitutil.GitError("unsafe remote HEAD alias")
                target = match[1].decode("utf-8")
                if _read_git(root, ["symbolic-ref", "--quiet", "--no-recurse", target], check=False).returncode != 1:
                    raise gitutil.GitError("unsafe remote HEAD alias target")
                _commit_object(root, _read_git(root, ["rev-parse", "--verify", target]).stdout.strip())
                continue
            if not re.fullmatch(rb"[0-9a-f]{40}\r?\n?", raw):
                raise gitutil.GitError("symbolic or malformed Git ref")
            sha = raw.decode("ascii").strip()
            _read_git(root, ["check-ref-format", name])
            if name.startswith("refs/heads/"):
                _commit_object(root, sha)
            elif _read_git(root, ["cat-file", "-t", sha]).stdout.strip() not in ("commit", "tag", "tree", "blob"):
                raise gitutil.GitError("unresolved Git ref")
    # Packed refs cannot be symbolic. Validate every entry and object using
    # the raw packed file, including refs that for-each-ref might omit.
    packed = common / "packed-refs"
    if packed.exists():
        with packed.open("rb") as handle:
            for idx, row in enumerate(handle):
                if idx >= _MAX_STORAGE_ENTRIES or len(row) > _MAX_REF_BYTES:
                    raise gitutil.GitError("packed ref audit exceeds bound")
                if row.startswith(b"#") or row.startswith(b"^"):
                    continue
                match = re.fullmatch(rb"([0-9a-f]{40}) (refs/[^\r\n\x00]+)\r?\n?", row)
                if not match:
                    raise gitutil.GitError("malformed packed ref")
                sha, name = (part.decode("utf-8") for part in match.groups())
                _read_git(root, ["check-ref-format", name])
                if name.startswith("refs/heads/"):
                    _commit_object(root, sha)
                elif _read_git(root, ["cat-file", "-t", sha]).stdout.strip() not in ("commit", "tag", "tree", "blob"):
                    raise gitutil.GitError("unresolved packed ref")
    # Every registered checkout HEAD must be detached at an actual commit or
    # reference a direct existing local branch, not a dangling tracking alias.
    heads = [common / "HEAD"]
    worktrees = common / "worktrees"
    if worktrees.exists():
        heads.extend(entry / "HEAD" for entry in worktrees.iterdir())
    if worktrees.exists():
        for entry in worktrees.iterdir():
            if (entry / "refs").exists() and any(p.is_file() for p in (entry / "refs").rglob("*")):
                raise gitutil.GitError("unsupported worktree-local reference storage")
    for head in heads:
        with head.open("rb") as handle:
            raw = handle.read(_MAX_REF_BYTES + 1)
        if re.fullmatch(rb"[0-9a-f]{40}\r?\n?", raw):
            _commit_object(root, raw.decode("ascii").strip())
        else:
            match = re.fullmatch(rb"ref: (refs/heads/[^\r\n\x00]+)\r?\n?", raw)
            if not match:
                raise gitutil.GitError("unsafe worktree HEAD")
            ref = match[1].decode("utf-8")
            _commit_object(root, _read_git(root, ["rev-parse", "--verify", ref]).stdout.strip())


def _audit_checkout_paths(root: Path, *commits: str) -> None:
    """Only ordinary tracked file destinations; do not traverse junctions."""
    checked = set()
    for sha in commits:
        names = []
        rows = _read_git(root, ["ls-tree", "-r", "-z", "--full-tree", sha]).stdout.split("\0")
        if len(rows) > _MAX_STORAGE_ENTRIES:
            raise gitutil.GitError("checkout path audit exceeds bound")
        for row in rows:
            if not row:
                continue
            meta, sep, name = row.partition("\t")
            fields = meta.split()
            relative = PurePosixPath(name)
            if (not sep or len(fields) != 3 or fields[0] not in ("100644", "100755")
                    or not name or relative.is_absolute() or ".." in relative.parts
                    or "\\" in name or ":" in name or "\ufffd" in name
                    or any(part.lower() == ".git" for part in relative.parts)
                    or len(relative.parts) > _MAX_STORAGE_DEPTH):
                raise gitutil.GitError("unsupported tracked checkout destination")
            names.append(name)
            for idx in range(1, len(relative.parts) + 1):
                path = root.joinpath(*relative.parts[:idx])
                directory = idx < len(relative.parts)
                identity = (path, directory)
                if identity in checked:
                    continue
                checked.add(identity)
                try:
                    _plain(path, directory)
                except FileNotFoundError:
                    break
        _reject_active_filters(root, names, for_checkout=True)
        _reject_active_filters(root, names, source=sha, for_checkout=True)


def _clean_canonical(root: Path) -> str:
    sha, branch, dirty = _own_worktree(root)
    if dirty or _index_masked(root) or branch != CANONICAL_BRANCH:
        raise gitutil.GitError("integration requires clean, unmasked canonical checkout")
    direct = _read_git(root, ["symbolic-ref", "--quiet", "--no-recurse", "HEAD"]).stdout.strip()
    if direct != f"refs/heads/{CANONICAL_BRANCH}":
        raise gitutil.GitError("integration HEAD does not name canonical branch directly")
    return sha


def integrate(*, allow_merge: bool) -> dict:
    result = {"ok": False, "action": None, "before": None, "after": None,
              "error": None, "at_utc": utc_now(), "phase": "admission"}
    dev = dev_root()
    try:
        # Check explicit mutation admission before any fetch, not after a
        # passive status task has already written Git data.
        receipt = _state_output(status_path().with_name("last_integrate.json"), dev, release_root())
        _state_output(status_path(), dev, release_root())
        before = _clean_canonical(dev)
        result["before"] = before
        _audit_integration_storage(dev)
        _audit_checkout_paths(dev, before)
        old = _tracking_sha(dev)
        origin = _origin_identity(dev)
        pinned = _observe_remote(dev)
        if _origin_identity(dev) != origin:
            raise gitutil.GitError("configured origin changed")
        result["status_before"] = {
            "synchronization_status": "degraded",
            "ahead": None, "behind": None, "divergence": "unknown",
            "github_sha": pinned, "local_development_sha": before,
            "github_sha_evidence": "observed_remote_ref",
        }
        with tempfile.TemporaryDirectory(prefix="elysia-sync-hooks-") as hooks:
            def mutate(args):
                return gitutil.run_git(dev, ["--no-replace-objects", "--no-lazy-fetch",
                    "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={hooks}",
                    "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                    "-c", "rerere.enabled=false", "-c", "merge.autoStash=false",
                    "-c", "submodule.recurse=false", "-c", "core.protectNTFS=true",
                    "-c", "core.protectHFS=true", *args], isolated_env=True, timeout=180.0)
            # Obtain only the pinned object in the deliberate workflow, no
            # destination, FETCH_HEAD, tag, prune, submodule or auto-maintenance.
            if _clean_canonical(dev) != before or _tracking_sha(dev) != old or _origin_identity(dev) != origin:
                raise gitutil.GitError("local integration identity changed")
            _audit_integration_storage(dev)
            result["phase"] = "pinned_object_acquisition"
            mutate(["fetch", "--no-prune", "--no-prune-tags", "--no-tags",
                    "--no-recurse-submodules", "--refmap=", "--no-write-fetch-head",
                    "--no-auto-maintenance", "--no-write-commit-graph", "--no-update-shallow", "--no-filter", REMOTE_NAME, pinned])
            _commit_object(dev, pinned)
            ahead, behind = _history_counts(dev, before, pinned)
            result["status_before"].update(ahead=ahead, behind=behind,
                synchronization_status="synchronized" if not ahead and not behind else
                "local_ahead_unpushed" if not behind else "updates_available" if not ahead else "diverged",
                divergence="identical" if not ahead and not behind else
                "local_ahead" if not behind else "remote_ahead" if not ahead else "diverged")
            if ahead and behind and not allow_merge:
                raise gitutil.GitError("diverged histories require deliberate --merge")
            if _clean_canonical(dev) != before or _tracking_sha(dev) != old or _observe_remote(dev) != pinned or _origin_identity(dev) != origin:
                raise gitutil.GitError("pinned local or remote identity changed")
            _audit_integration_storage(dev)
            _audit_checkout_paths(dev, before, pinned)
            # Keep promotion preflight's fully qualified tracking ref current.
            # No shorthand ref is ever passed to merge (local branch collisions).
            result["phase"] = "tracking_refresh"
            mutate(["update-ref", "--no-deref", _tracking_ref(), pinned, old or "0" * 40])
            if _tracking_sha(dev) != pinned or _clean_canonical(dev) != before or _origin_identity(dev) != origin:
                raise gitutil.GitError("tracking or local identity changed")
            result["phase"] = "exact_commit_integration"
            if not behind:
                action = "noop_already_up_to_date"
            elif not ahead:
                mutate(["merge", "--ff-only", "--no-overwrite-ignore", pinned])
                action = "fast_forward"
            else:
                mutate(["merge", "--no-ff", "--no-overwrite-ignore", "-m", f"merge({CANONICAL_BRANCH}): integrate {pinned}", pinned])
                action = "merge"
            after = _clean_canonical(dev)
            result["after"] = after
            if (action == "fast_forward" and after != pinned
                    or action == "noop_already_up_to_date" and after != before
                    or action == "merge" and (
                        _read_git(dev, ["rev-parse", "--verify", "HEAD^1"]).stdout.strip() != before
                        or _read_git(dev, ["rev-parse", "--verify", "HEAD^2"]).stdout.strip() != pinned)
                    or _tracking_sha(dev) != pinned or _observe_remote(dev) != pinned or _origin_identity(dev) != origin):
                raise gitutil.GitError("final integrated identity does not match pinned evidence")
            result["action"] = action
        result["phase"] = "final_verification"
        after_status = build_status(do_fetch=False)
        result["status_after"] = {key: after_status.get(key) for key in (
            "synchronization_status", "local_development_sha", "github_sha")}
        if after_status.get("local_development_sha") != result["after"] or after_status.get("github_sha") != pinned:
            raise gitutil.GitError("final status identity is unavailable")
        result["phase"] = "complete"
        result["ok"] = True
        save_json(receipt, result)
    except (gitutil.GitError, OSError, ValueError, UnicodeError):
        # Avoid exposing remote credentials and arbitrary filesystem paths.
        result["ok"] = False
        result["error"] = "integration refused or incomplete; inspect local checkout before retrying"
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Integrate GitHub canonical branch into Elysia-Dev")
    parser.add_argument(
        "--merge",
        action="store_true",
        help="Allow non-ff merge when histories diverged (still refuses dirty trees)",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = integrate(allow_merge=args.merge)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"ok={result['ok']} action={result['action']} before={result['before']} after={result['after']}")
        if result.get("error"):
            print(f"error: {result['error']}", file=sys.stderr)
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
