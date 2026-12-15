# Five-Agent ChatGPT Relay

Operator tooling for the Elysia manual development cycle (FIX / TEST / INTEGRATE / VERIFY / ORCHESTRATOR).

It attaches to a local Edge profile over CDP (`127.0.0.1:9222`), reads finished ChatGPT replies, and sends `N` (or approved text) to the next role. When a conversation hits ChatGPT’s length limit it can auto-renew: open a new Elysia-project chat, paste the matching file from `agent_instructions/`, rename, pin, and continue.

This is **not** part of the Elysia runtime. It does not call models or GitHub APIs itself.

## Setup

1. Run `install.bat` once (Playwright Python package + desktop shortcuts).
2. Start **Relay Browser**, sign into ChatGPT, open/pin the five role chats.
3. Start **Five-Agent Relay**, assign windows, press **Start**.

## Tests

```bat
python test_logic.py
python test_relay.py
```

`test_logic.py` needs no browser. `test_relay.py` needs Playwright Chromium.

## Runtime files (local only)

Ignored by git: `relay_state.json`, `relay.log`, lock files. Browser profile lives under `%LOCALAPPDATA%\FiveAgentRelay\`.
