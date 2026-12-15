# Agent instructions — Elysia Windows permanent sync

Read and follow [docs/WINDOWS_PERMANENT_SYNC.md](docs/WINDOWS_PERMANENT_SYNC.md).

## Non-negotiable

- Canonical branch: `integration/windows-canonical` (not ad-hoc worktree-only tips).
- After each completed local development task: test → secrets review → commit → push → record SHA/evidence.
- Never force-push protected branches, never `reset --hard` away uncommitted work, never auto-merge `main`.
- Never activate cloud providers or autonomy; never replace operational data with repo copies.
- Do not invent a second Windows app or duplicate authorization / memory / execution / registry frameworks.
- Promote to `C:\Users\Owner\Elysia-Windows-Release` only after tests; keep `elysia1` pointed at that release launcher.

## Commands

```bat
python tools\windows_sync\sync_check.py
python tools\windows_sync\status_report.py --fetch --write
python tools\windows_sync\sync_integrate.py
python tools\windows_sync\promote_release.py
python scripts\run_windows_intel_rc_tests.py
```

## Manual five-agent ChatGPT relay (operator tooling)

The FIX / TEST / INTEGRATE / VERIFY / ORCHESTRATOR ChatGPT cycle is driven by a **local operator tool**, not by the Windows runtime:

- Path: [`tools/five_agent_relay/`](tools/five_agent_relay/)
- Install: `tools\five_agent_relay\install.bat`
- Role prompts: `tools/five_agent_relay/agent_instructions/` — **project-owned and evolvable** via the normal agent cycle (not a frozen external copy)
- Assignment notes for #212: `tools/five_agent_relay/ASSIGNMENT_FOR_212.md`

When a ChatGPT role chat is renewed, the relay pastes whatever prompt version is currently in that folder (or `ELYSIA_RELAY_PROMPTS`). Improving routing/format rules means editing those files, testing, and integrating — the next renew picks them up.

Do not fold this into `elysia/agents/` or the packaged Windows app. It attaches to a local Edge DevTools port and only runs on the operator machine.
