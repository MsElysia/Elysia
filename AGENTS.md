# Agent instructions — Elysia Windows permanent sync

Read and follow [docs/WINDOWS_PERMANENT_SYNC.md](docs/WINDOWS_PERMANENT_SYNC.md).

## Standing architecture directive for every agent

Follow [master issue #11](https://github.com/MsElysia/Elysia/issues/11) and the [product sequence in #232](https://github.com/MsElysia/Elysia/issues/232). Check current assignments in [MANUAL](https://github.com/MsElysia/Elysia/issues/212) and [AUTO](https://github.com/MsElysia/Elysia/issues/233) before choosing work. Read the issue bodies first.

Elysia is an AI-native, provider-independent Intelligence Operating System. AI processing is fundamental to her intended operation. Deterministic programming supports, coordinates, verifies and preserves that intelligence. Model-free operation provides degraded functionality, recovery and testing. Successful model-free tests alone cannot establish completion of an AI-dependent capability.

- Prefer authorized local AI for interpreting each memory chunk, question and task, selecting context, preparing prompts, coordinating specialists, reviewing and learning from outcomes. Preserve operator control and current source evidence across model changes. Keep exact computation, permissions, validation and persistence in code.
- Follow [#234](https://github.com/MsElysia/Elysia/issues/234) for the first complete workflow. Treat proposed meanings as untrusted until validated under the existing approval rules. If AI processing cannot run, keep recovery available and identify what remains incomplete.
- State the user-visible improvement, model role and deterministic checks in relevant assignments and handoffs. Report simulated behavior, real inference, fallback and installed acceptance separately. A scoped engineering repair can pass while AI acceptance remains open. Compare held-out results, cost, latency and operator effort. No expansion of execution, data, provider, budget, autonomy or release authority.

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

## Optional development lookup

For a bounded source and test lookup, see docs/development_map.json and docs/ASTRA.md.
Example from the repository root: `python -B tools/development_map.py manual 2 resume`.
Use the assigned lane and role. Only the live relay (#212 manual or #233 AUTO)
determines ownership and handoffs under #11. A missing lookup never blocks work.
