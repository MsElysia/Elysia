# Windows ↔ GitHub permanent synchronization

## Goal

One authoritative Elysia codebase on the canonical GitHub branch, one development workspace on Windows, and one verified operational release install. Completed work is not left stranded on a single machine or in disconnected draft branches.

## Canonical identities

| Role | Path / ref |
|------|------------|
| Canonical GitHub branch | `integration/windows-canonical` on `MsElysia/Elysia` |
| Development workspace | `C:\Users\Owner\Elysia-Dev` (junction → integration worktree) |
| Verified release install | `C:\Users\Owner\Elysia-Windows-Release` |
| Sync state (not memory) | `C:\Users\Owner\Elysia-Sync-State` |
| Operational data | `C:\Users\Owner\Elysia-Windows-Integration-Data` (**never** replaced by git sync) |
| Preserved pilot | `C:\Users\Owner\Elysia-Verified-Pilot` + `Elysia-Verified-Pilot-Data` |
| Desktop shortcut | `elysia1` → release `pilot\START_ELYSIA1.bat` |

Treat `main` as protected by project policy. Verify effective GitHub rules independently before integration. This workflow **does not** auto-merge `main`.

## Agent workflow (mandatory after each completed local task)

1. Run relevant tests (`scripts/run_windows_intel_rc_tests.py` and/or focused pytest). If an offline runner's dependencies are uncertain, use the [read-only test readiness preflight](OFFLINE_TEST_READINESS.md) first; it is not test acceptance.
2. Run secrets scan: `python -m tools.windows_sync.secrets_scan` via promote or manual review of changed files.
3. Commit on `integration/windows-canonical` with a clear message.
4. Push to `origin integration/windows-canonical`.
5. Record exact SHA + test evidence under `C:\Users\Owner\Elysia-Sync-State\` (status JSON / promote logs).
6. Only after tests pass, promote to the release install (`promote_release.py`).
7. Do **not** create competing “master” apps or duplicate authorization/memory/execution frameworks.

## Sync tooling

```text
tools/windows_sync/sync_check.py       # passive remote query + status (startup / hourly)
tools/windows_sync/sync_integrate.py   # explicit pinned fetch + FF (or --merge) into Dev
tools/windows_sync/promote_release.py  # backup + tested promote to release install
tools/windows_sync/status_report.py    # operator-facing report
tools/windows_sync/install_hourly_task.ps1
```

Safety rules encoded in tooling:

- Startup/hourly status queries the configured origin's exact canonical branch without downloading objects, writing FETCH_HEAD, changing tracking refs, or refreshing the DEV index. Network failure or missing history is degraded evidence, not synchronization.
- Only explicit `sync_integrate.py` obtains pinned objects in DEV, refreshes its fully qualified canonical tracking ref and integrates by exact commit SHA. It refuses dirty/masked or noncanonical checkouts, redirected/ambiguous Git storage (including reflogs), dangling local refs, incomplete history, unsupported backends/configuration and changed identity. A conflict or incomplete operation requires inspection; no automatic reset/discard. The bounded files-backend admission is not a sandbox against arbitrary concurrent Git/filesystem changes or executable transport configuration.
- Integration uses Git with `--no-lazy-fetch` and verified files-backend support; older Git without these capabilities fails closed. Active external clean/smudge/process filters, custom merge drivers, submodules, redirected tracked destinations, partial/shallow repositories and external object pools are conservatively refused for integration. Passive status also refuses active external clean/process filters or submodules rather than executing unverified nested behavior. Unused globally configured filters do not block ordinary repositories.
- Git split-index is intentionally unsupported by passive status and explicit integration. Even read-only Git commands can refresh shared-index modification times. Before index inspection, the tools verify own/shared metadata directories and refuse sharedindex entries (including stale, dangling, redirected or malformed entries), active split-index configuration, a split-index link extension even if its shared file is missing, or ambiguous index storage. Ordinary SHA-1 index versions 2/3/4 are structurally checked within bounded size and entry limits; unsupported formats fail closed. Release source is unverified rather than falling back to a marker when unsafe metadata is found. Use a verified ordinary non-split checkout for recovery; these tools never convert, delete, touch or restore index metadata automatically.
- Promotion's existing preflight still requires the pinned canonical tracking ref and its own live remote validation: run explicit integration when safe before seeking promotion authorization. A fresh status query alone does not refresh the tracking ref or authorize release.
- Promote refuses secret-scan hits and failed intel-slice tests (unless explicitly skipped).
- Operational memory/credentials/settings/databases are never overwritten with repository copies.
- Previous release source tree is copied under `guardian_backups\elysia-release-versions` before update.

## Operator status fields

`status_report.py` / `Elysia-Sync-State\sync_status.json` expose:

- GitHub SHA (configured origin advertisement, not independent origin authentication), local development SHA, installed release source SHA. `installed_runtime_sha` is a legacy source alias, not a live process.
- `fetch_requested`, `fetch_attempted`, `fetch_ok` are legacy remote-query fields; `fetch_ok=true` means an exact tip advertisement, not an object fetch, cache refresh, comparison, or integration. `github_sha_evidence=observed_remote_ref` identifies fresh observation; `cached_tracking_ref` applies only to no-fetch and is not fresh evidence.
- `history_comparison_verified`, ahead/behind, divergence and remote updates pending: when complete direct local commit history is unavailable, counts and remote update state are null, divergence unknown, status degraded, and prior last-successful timestamp preserved. No-fetch does not set fresh remote updates pending. `tracking_cache_refreshed` is always false for passive status.
- Synchronization status describes source identities and checkout evidence only, not actual integration, installed app startup, memory recovery or operational backup. `pending_updates` includes evidence needing attention.

## Hourly + startup checks

- Launchers call `sync_check.py` on startup unless `ELYSIA_SYNC_ON_LAUNCH=0`.
- Install hourly task: `powershell -File tools\windows_sync\install_hourly_task.ps1`

## Deliberately excluded duplicate frameworks

PRs that introduce parallel GuardianCore task/calculator stacks (historically #173–#176) must not be blind-merged into this branch. Document gaps and port missing *behaviors* into the existing Windows composition / restricted paths instead.

## Round-trip verification checklist

1. Local commit on Dev → push → GitHub SHA visible via `sync_check --json`
2. Passive status observes exact remote tip; explicit safe integration obtains missing commits and refreshes pinned tracking ref → SHAs match
3. `promote_release.py` → installed runtime SHA equals GitHub/Dev SHA
4. `elysia1` launches release install; restart recovers; ops data untouched
