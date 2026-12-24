#!/usr/bin/env python3
"""Observe configured origin and local history without fetching into DEV."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import struct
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
    DEFAULT_STATE_ROOT, STATUS_FILE, env_path,
)


def status_path() -> Path:
    # Unlike paths.status_path(), resolving a destination must not create a
    # directory before checking that it is outside the code repositories.
    return env_path("ELYSIA_SYNC_STATE_ROOT", DEFAULT_STATE_ROOT) / STATUS_FILE


class _IndexAdmissionError(gitutil.GitError):
    """Index evidence cannot safely be read without metadata mutation."""


_MAX_METADATA_POINTER = 4096
_MAX_METADATA_ENTRIES = 100_000
_MAX_INDEX_BYTES = 64 * 1024 * 1024


def _plain_metadata(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            or (not stat.S_ISDIR(info.st_mode) if directory else
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
        raise _IndexAdmissionError("redirected or unsupported Git metadata")


def _metadata_directory(path: Path) -> Path:
    # Check the lexical path and its ancestors, not just the resolved target.
    # Normal linked worktree pointers may contain '..'; refuse aliases that make
    # lexical and actual resolution disagree.
    normalized = Path(os.path.abspath(path))
    if normalized.resolve(strict=True) != normalized:
        raise _IndexAdmissionError("ambiguous Git metadata directory")
    for entry in (path, *path.parents, normalized, *normalized.parents):
        _plain_metadata(entry, directory=True)
    return normalized


def _metadata_pointer(path: Path, *, prefix: bytes = b"") -> Path:
    _plain_metadata(path, directory=False)
    with path.open("rb") as handle:
        raw = handle.read(_MAX_METADATA_POINTER + 1)
    if len(raw) > _MAX_METADATA_POINTER or not raw.startswith(prefix):
        raise _IndexAdmissionError("invalid Git metadata pointer")
    match = re.fullmatch(rb"([^\r\n\x00]+)\r?\n?", raw[len(prefix):])
    if not match:
        raise _IndexAdmissionError("invalid Git metadata pointer")
    target = Path(match[1].decode("utf-8"))
    if target.drive and not target.is_absolute():
        raise _IndexAdmissionError("ambiguous Git metadata drive")
    if not target.is_absolute():
        target = path.parent / target
    return _metadata_directory(target)


def _metadata_layout(root: Path) -> tuple[Path, Path]:
    """Locate own and common metadata from plain directories/pointers only.

    This discovery performs no Git command or index read. In particular, it
    is safe to use for state destination separation before index admission.
    """
    try:
        root = _metadata_directory(root)
        dotgit = root / ".git"
        info = dotgit.lstat()
        if stat.S_ISDIR(info.st_mode):
            own = _metadata_directory(dotgit)
        else:
            own = _metadata_pointer(dotgit, prefix=b"gitdir: ")
        commondir = own / "commondir"
        try:
            commondir.lstat()
        except FileNotFoundError:
            common = own
        else:
            common = _metadata_pointer(commondir)
        if own != common and own.parent != common / "worktrees":
            raise _IndexAdmissionError("ambiguous linked Git metadata")
        return own, common
    except (OSError, ValueError, UnicodeError, RuntimeError) as exc:
        if isinstance(exc, _IndexAdmissionError):
            raise
        raise _IndexAdmissionError("Git metadata layout unavailable") from exc


def _reject_split_index_extension(path: Path) -> None:
    """Read only the ordinary SHA-1 index framing (versions 2/3/4).

    The mandatory 'link' extension identifies split-index even when its
    sharedindex file is missing. Do not ask Git to inspect the index: that
    can freshen the shared file. Bound and validate framing rather than
    searching arbitrary path/extension payload bytes for the word 'link'.
    """
    with path.open("rb") as handle:
        raw = handle.read(_MAX_INDEX_BYTES + 1)
    if len(raw) > _MAX_INDEX_BYTES or len(raw) < 32 or raw[:4] != b"DIRC":
        raise _IndexAdmissionError("unverified Git index framing")
    version, count = struct.unpack_from(">II", raw, 4)
    end = len(raw) - 20  # SHA-1 index checksum (or all-zero skipHash).
    if version not in (2, 3, 4) or count > _MAX_METADATA_ENTRIES:
        raise _IndexAdmissionError("unsupported Git index version or entry count")
    checksum = raw[end:]
    if checksum != bytes(20) and hashlib.sha1(raw[:end]).digest() != checksum:
        raise _IndexAdmissionError("unverified Git index checksum")
    pos = 12
    previous_length = 0
    for _ in range(count):
        start = pos
        if pos + 62 > end:
            raise _IndexAdmissionError("truncated Git index entry")
        flags = struct.unpack_from(">H", raw, pos + 60)[0]
        pos += 62
        if flags & 0x4000:  # extended flags are present in versions 3/4
            if version == 2 or pos + 2 > end:
                raise _IndexAdmissionError("unsupported Git index entry flags")
            pos += 2
        if version == 4:
            # Git index v4 stores a variable-length count of bytes removed
            # from the previous path, then a NUL-terminated path suffix.
            removed = 0
            for group in range(10):
                if pos >= end:
                    raise _IndexAdmissionError("truncated Git index path prefix")
                byte = raw[pos]
                pos += 1
                removed = ((removed + 1) << 7 if group else 0) | (byte & 0x7f)
                if not byte & 0x80:
                    break
            else:
                raise _IndexAdmissionError("unverified Git index path prefix")
            if removed > previous_length:
                raise _IndexAdmissionError("invalid Git index path prefix")
        nul = raw.find(b"\0", pos, end)
        if nul < 0:
            raise _IndexAdmissionError("truncated Git index path")
        length = nul - pos if version != 4 else previous_length - removed + nul - pos
        if min(length, 0xfff) != flags & 0xfff:
            raise _IndexAdmissionError("unverified Git index path length")
        previous_length = length
        pos = nul + 1
        if version != 4:
            padded = start + ((pos - start + 7) & ~7)
            if padded > end or any(raw[pos:padded]):
                raise _IndexAdmissionError("unverified Git index padding")
            pos = padded
    while pos < end:
        if end - pos < 8:
            raise _IndexAdmissionError("truncated Git index extension")
        signature = raw[pos:pos + 4]
        if signature == b"link":
            raise _IndexAdmissionError("split-index link extension is unsupported")
        length = struct.unpack_from(">I", raw, pos + 4)[0]
        pos += 8
        if length > end - pos:
            raise _IndexAdmissionError("truncated Git index extension payload")
        # Unknown optional uppercase extensions are ignored by Git. Unknown
        # mandatory lowercase extensions are not evidence of a safe layout.
        if not (65 <= signature[0] <= 90 or signature == b"sdir"):
            raise _IndexAdmissionError("unsupported mandatory Git index extension")
        pos += length


def _admit_index_reads(root: Path) -> tuple[Path, Path]:
    """Refuse shared/split indexes before any Git operation can read one.

    Git intentionally freshens sharedindex mtimes even under no-optional-locks.
    Do not parse, convert, touch or resolve sharedindex entries; their presence
    (even stale, dangling, or malformed) is enough to refuse. The verified
    own and common dirs cover ordinary and linked worktree index placement.
    """
    try:
        own, common = _metadata_layout(root)
        for directory in {own, common}:
            for count, entry in enumerate(directory.iterdir(), 1):
                if count > _MAX_METADATA_ENTRIES:
                    raise _IndexAdmissionError("Git metadata inspection exceeds bound")
                if entry.name.lower().startswith("sharedindex."):
                    raise _IndexAdmissionError("split-index/sharedindex metadata is unsupported")
        _plain_metadata(own / "index", directory=False)
        _reject_split_index_extension(own / "index")
        for directory in {own, common}:
            try:
                (directory / "index.lock").lstat()
            except FileNotFoundError:
                continue
            raise _IndexAdmissionError("active or redirected Git index lock")
        # Only path-discovery/config commands here; both tested Git versions
        # leave sharedindex mtimes alone on these commands. Verify the paths
        # against the previously checked raw layout before any index reads.
        queries = [(["rev-parse", "--absolute-git-dir"], own),
                   (["rev-parse", "--path-format=absolute", "--git-common-dir"], common),
                   (["rev-parse", "--path-format=absolute", "--git-path", "index"], own / "index")]
        for args, expected in queries:
            actual = Path(_read_git(root, args).stdout.strip())
            if not actual.is_absolute() or actual != expected:
                raise _IndexAdmissionError("Git index storage location is ambiguous")
        split = _read_git(root, ["config", "--bool", "--get", "core.splitIndex"], check=False)
        if split.returncode != 1 and not (split.returncode == 0 and split.stdout.strip() == "false"):
            raise _IndexAdmissionError("split-index configuration unsupported or unverified")
        return own, common
    except (gitutil.GitError, OSError, ValueError, UnicodeError, RuntimeError) as exc:
        if isinstance(exc, _IndexAdmissionError):
            raise
        raise _IndexAdmissionError("Git index metadata admission unavailable") from exc


def _state_output(path: Path, dev: Path, release: Path) -> Path:
    """Admit a separate state file; refuse redirected output/temp files."""
    output = path.absolute()
    parent = output.parent.resolve()
    output = parent / output.name
    protected = [dev.resolve(), release.resolve(), OPERATIONAL_DATA_ROOT.resolve(),
                 PRESERVED_PILOT_ROOT.resolve(), PRESERVED_PILOT_DATA.resolve()]
    # Linked worktrees keep metadata elsewhere. Locate it without Git
    # index reads; if ambiguous, no state output can be proven separate.
    for root in (dev, release):
        try:
            (root / ".git").lstat()
        except FileNotFoundError:
            continue
        own, common = _metadata_layout(root)
        protected.extend((own, common))
    if any(output.is_relative_to(root) for root in protected):
        raise gitutil.GitError("sync state destination overlaps code or metadata")
    for file in (output, output.with_suffix(output.suffix + ".tmp")):
        try:
            info = file.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise gitutil.GitError("redirected sync state destination")
    return output


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_git(root: Path, args: list[str], **kwargs):
    # Git may otherwise write index extensions, run a filesystem-monitor
    # command or download missing promisor objects during innocent reads.
    # Older Git without --no-lazy-fetch fails closed.
    return gitutil.run_git(
        root, ["--no-optional-locks", "--no-lazy-fetch", "--no-replace-objects",
               "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
               "-c", "core.commitGraph=false",
               *args], isolated_env=True, **kwargs,
    )


def _reject_active_filters(root: Path, names: list[str], *, source: str | None = None,
                           for_checkout: bool = False) -> None:
    # Git for Windows commonly configures LFS globally. An unused filter
    # config is not itself unsafe; check actual tracked-file attributes
    # without executing a driver. Refuse active configured commands.
    pattern = r"^filter\..*\.(clean|process|smudge)$" if for_checkout else r"^filter\..*\.(clean|process)$"
    config = _read_git(root, ["config", "--name-only", "--get-regexp", pattern], check=False)
    if config.returncode == 1:
        return
    if config.returncode != 0:
        raise gitutil.GitError("unreadable Git filter configuration")
    drivers = {key.split(".", 1)[1].rsplit(".", 1)[0] for key in config.stdout.splitlines()}
    prefix = ["check-attr", "-z"]
    if source is not None:
        prefix.extend(["--source", source])
    prefix.extend(["filter", "--"])
    # Keep command-line lengths bounded on Windows; never pipe pathnames
    # through a shell. Validate that Git supplied one attribute per input.
    if len(names) > 100_000:
        raise gitutil.GitError("filter audit exceeds bound")
    chunk = []
    size = 0
    def inspect(paths: list[str]) -> None:
        if not paths:
            return
        fields = _read_git(root, prefix + paths).stdout.split("\0")
        if fields[-1] != "" or len(fields) != len(paths) * 3 + 1:
            raise gitutil.GitError("incomplete Git filter attribute observation")
        for i, name in enumerate(paths):
            path, attribute, value = fields[i * 3:i * 3 + 3]
            if path != name or attribute != "filter" or value in drivers:
                raise gitutil.GitError("active external filter or ambiguous filter attributes")
    for name in names:
        if not name or "\ufffd" in name or len(name) > 4000:
            raise gitutil.GitError("unverifiable tracked path")
        estimate = 2 * len(name) + 4
        if size + estimate > 8000:
            inspect(chunk)
            chunk, size = [], 0
        chunk.append(name)
        size += estimate
    inspect(chunk)


def _own_worktree(root: Path) -> tuple[str, str | None, bool]:
    """Read the actual worktree rooted here, including linked worktrees.

    Ignore ambient GIT_* overrides for every status command. Explicitly
    include untracked files even if repository status configuration hides them.
    """
    if not root.is_dir():
        raise gitutil.GitError("not an own Git checkout")
    try:
        (root / ".git").lstat()
    except FileNotFoundError:
        raise gitutil.GitError("not an own Git checkout")
    except OSError as exc:
        raise _IndexAdmissionError("Git metadata unavailable") from exc
    _admit_index_reads(root)
    top = _read_git(root, ["rev-parse", "--show-toplevel"]).stdout.strip()
    if not top or Path(top).resolve() != root.resolve():
        raise gitutil.GitError("not the root of its Git checkout")
    sha = _read_git(root, ["rev-parse", "--verify", "HEAD^{commit}"]).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise gitutil.GitError("invalid committed HEAD")
    branch = _read_git(root, ["branch", "--show-current"]).stdout.strip() or None
    index = _read_git(root, ["ls-files", "--stage", "-z"]).stdout.split("\0")
    tracked = []
    for row in index:
        if not row:
            continue
        meta, sep, name = row.partition("\t")
        if not sep or meta.startswith("160000 "):
            raise gitutil.GitError("unverified submodule or index entry")
        tracked.append(name)
    _reject_active_filters(root, tracked)
    porcelain = _read_git(
        root, ["status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"],
    ).stdout
    return sha, branch, bool(porcelain.strip())


def _index_masked(root: Path) -> bool:
    """Read index flags without changing them. Git status can hide these paths."""
    _admit_index_reads(root)
    raw = _read_git(root, ["ls-files", "-v", "-z"]).stdout
    return any(entry[:1] == "S" or entry[:1].islower()
               for entry in raw.split("\0") if entry)


def _tracking_ref() -> str:
    return f"refs/remotes/{REMOTE_NAME}/{CANONICAL_BRANCH}"


def _tracking_sha(root: Path) -> str | None:
    ref = _tracking_ref()
    # Do not follow a symbolic tracking ref, even when it resolves to a commit.
    symbolic = _read_git(root, ["symbolic-ref", "--quiet", "--no-recurse", ref],
                               check=False)
    if symbolic.returncode != 1:
        raise gitutil.GitError("canonical tracking ref is symbolic or unavailable")
    result = _read_git(root, ["rev-parse", "--verify", ref],
                             check=False)
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise gitutil.GitError("invalid canonical tracking ref")
    # Tracking refs must identify commits directly, not peeled tag/blob aliases.
    if _read_git(root, ["cat-file", "-t", sha]).stdout.strip() != "commit":
        raise gitutil.GitError("canonical tracking ref is not a commit")
    return sha


def _origin_identity(root: Path) -> str:
    # Compare configured effective transport identity in memory only; never
    # put the URL (which can contain credentials) in JSON or error output.
    urls = _read_git(root, ["remote", "get-url", "--all", REMOTE_NAME]).stdout.splitlines()
    if len(urls) != 1 or not urls[0].strip():
        raise gitutil.GitError("ambiguous configured origin")
    return urls[0]


def _observe_remote(root: Path) -> str:
    """Exactly one advertised SHA for the configured origin canonical branch.

    No refspec destination, FETCH_HEAD, object download or cache write.
    A tip advertisement is not proof that the object or its history is local.
    """
    identity = _origin_identity(root)
    ref = f"refs/heads/{CANONICAL_BRANCH}"
    raw = _read_git(root, ["ls-remote", "--exit-code", "--refs", "--symref", REMOTE_NAME, ref],
                    timeout=180.0).stdout
    rows = raw.splitlines()
    if len(rows) != 1:
        raise gitutil.GitError("canonical remote observation is ambiguous")
    parts = rows[0].split("\t")
    if len(parts) != 2 or parts[1] != ref or not re.fullmatch(r"[0-9a-f]{40}", parts[0]) or parts[0] == "0" * 40:
        raise gitutil.GitError("canonical remote observation is invalid")
    if _origin_identity(root) != identity:
        raise gitutil.GitError("configured origin changed during observation")
    return parts[0]


def _history_counts(root: Path, local: str, remote: str) -> tuple[int, int]:
    if _read_git(root, ["rev-parse", "--is-shallow-repository"]).stdout.strip() != "false":
        raise gitutil.GitError("incomplete local history")
    grafts = Path(_read_git(root, ["rev-parse", "--path-format=absolute", "--git-path", "info/grafts"]).stdout.strip())
    if not grafts.is_absolute() or grafts.exists():
        raise gitutil.GitError("unverified grafted local history")
    for sha in (local, remote):
        if _read_git(root, ["cat-file", "-t", sha]).stdout.strip() != "commit":
            raise gitutil.GitError("history object unavailable or not a commit")
    counts = []
    for revision_range in (f"{remote}..{local}", f"{local}..{remote}"):
        result = _read_git(root, ["rev-list", "--count", revision_range])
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
    except _IndexAdmissionError:
        # An unsafe checkout is not a legacy marker-only installation.
        return None, "git_checkout_index_unsupported", None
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
        "history_comparison_verified": False,
        "tracking_cache_refreshed": False,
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
            "are not full-byte content attestation; active process was not verified",
            "Legacy fetch fields describe a remote tip query only; no DEV object download or tracking cache refresh"
        ],
        "errors": [],
    }

    try:
        output = _state_output(status_path(), dev, release)
    except _IndexAdmissionError:
        status["errors"].append("Git metadata layout unverified; separate sync state destination cannot be established; no status written")
        status["synchronization_status"] = "blocked"
        status["pending_updates"] = True
        return status
    except (gitutil.GitError, OSError, ValueError):
        status["errors"].append("unsafe or unavailable sync state destination; no status written")
        status["synchronization_status"] = "blocked"
        status["pending_updates"] = True
        return status
    try:
        prev = load_json(output)
    except (OSError, UnicodeError):
        prev = {}
    if isinstance(prev, dict):
        status["last_successful_check_utc"] = prev.get("last_successful_check_utc")

    if not dev.is_dir():
        status["errors"].append(f"dev_root missing: {dev}")
        status["synchronization_status"] = "blocked"
        status["pending_updates"] = True
        save_json(output, status)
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
            save_json(output, status)
            return status
        if dev_dirty:
            status["notes"].append("dev worktree has uncommitted changes; integrate will refuse auto-merge")
    except _IndexAdmissionError:
        status["local_development_sha"] = None
        status["dev_branch"] = None
        status["dev_dirty"] = None
        status["dev_index_masked"] = None
        status["errors"].append("dev index metadata unsupported or unverified; split-index/sharedindex is not inspected")
        status["synchronization_status"] = "blocked"
        status["pending_updates"] = True
        save_json(output, status)
        return status
    except (gitutil.GitError, OSError, ValueError):
        status["errors"].append("dev identity unavailable: own committed Git checkout required")
        status["synchronization_status"] = "blocked"
        status["pending_updates"] = True
        save_json(output, status)
        return status

    if do_fetch:
        status["fetch_attempted"] = True
        try:
            remote_sha = _observe_remote(dev)
            if not isinstance(remote_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", remote_sha):
                raise gitutil.GitError("invalid remote observation")
        except (gitutil.GitError, OSError, ValueError):
            # Diagnostics can contain credentials or paths.
            status["fetch_error"] = "canonical branch observation failed"
            status["errors"].append(status["fetch_error"])
            status["synchronization_status"] = "degraded"
            status["pending_updates"] = True
            save_json(output, status)
            return status
    else:
        try:
            remote_sha = _tracking_sha(dev)
        except (gitutil.GitError, OSError, ValueError):
            remote_sha = None
        status["notes"].append("remote query skipped; GitHub SHA is cached and not freshly verified")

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
        status["github_sha_evidence"] = "observed_remote_ref" if do_fetch else "cached_tracking_ref"
        if do_fetch:
            status["notes"].append("Observed configured origin canonical branch without downloading objects or refreshing tracking cache; origin identity not independently verified")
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
            status["errors"].append("cannot compare local and remote commit history; objects or complete history may be unavailable")
        else:
            status["ahead"], status["behind"] = ahead, behind
            status["history_comparison_verified"] = True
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
    if release_evidence == "git_checkout_index_unsupported":
        status["release_verification_status"] = "release_source_index_unsupported"
        status["pending_updates"] = True
        status["errors"].append("release index metadata unsupported or unverified; split-index/sharedindex is not inspected")
    elif release_sha is None:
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

    save_json(output, status)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Elysia Windows sync check (read-only remote observation)")
    parser.add_argument("--no-fetch", action="store_true", help="Record status without remote query")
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
        print("Passive status never refreshes DEV tracking cache or downloads objects")
        print(f"history_comparison_verified: {status['history_comparison_verified']}")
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
