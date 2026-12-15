# Assignment: Incorporate Five-Agent Relay into Elysia tooling

**Repository:** MsElysia/Elysia  
**Canonical:** `integration/windows-canonical`  
**Candidate branch (local):** `codex/five-agent-relay-tools`  
**Worktree:** `C:\Users\Owner\Elysia-FiveAgentRelay-Packet`  
**Relay issue:** #212  
**Automatic lane:** #233 (do not overlap AUTO work)

## Goal

Land the working Five-Chat Relay as operator tooling under:

`tools/five_agent_relay/`

so the manual ChatGPT agent cycle is versioned with the project, installable from the repo, and documented for operators/agents.

## Why

The relay is already proven on the operator machine (handoffs, full-chat auto-renew, crash-safe pending state). It belongs beside `tools/windows_sync/`, not inside the Windows runtime or `elysia/agents/`.

The important difference from keeping prompts only beside the desktop shortcut: **Elysia can evolve the five role prompts**. They stop being static operator paste-files and become repo artifacts under `tools/five_agent_relay/agent_instructions/`. ORCHESTRATOR/FIX may improve routing and response rules through #212; after INTEGRATE, the next auto-renew pastes the new text.

## Scope (FIX)

1. Keep package at `tools/five_agent_relay/` (already staged on this candidate branch).
2. Ensure filenames are clean (`relay.pyw`, `install.bat`, `open_relay_browser.bat`, `agent_instructions/`).
3. Confirm `.gitignore` excludes `relay_state.json`, logs, locks, caches.
4. Add a short pointer in `AGENTS.md` to this tool (operator relay; not runtime).
5. Run `python tools/five_agent_relay/test_logic.py` and record evidence.
6. Commit/push candidate; do not merge `main`; do not force-push canonical.

## Out of scope

- Merging to `main`
- Changing protected settings, providers, or operational data
- Rewriting in-process Elysia agents to replace ChatGPT roles
- Embedding browser automation into the Windows app service

## Acceptance

- `tools/five_agent_relay/` present with prompts, relay, install scripts, tests, README
- `test_logic.py` passes
- `AGENTS.md` mentions the tool path
- Candidate SHA recorded in #212 with test evidence
- Ready for independent TEST, then INTEGRATE into `integration/windows-canonical`

## Routing after FIX completes

Independent testing of the packet:
NEXT: 2 TEST

If packaging/docs still need implementation work:
NEXT: 1 FIX

If blocked on GitHub auth/push only (operator credential):
NEXT: NONE
