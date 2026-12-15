# Five-Agent ChatGPT Relay

Operator tooling for the Elysia manual development cycle (FIX / TEST / INTEGRATE / VERIFY / ORCHESTRATOR).

It attaches to a local Edge profile over CDP (`127.0.0.1:9222`), reads finished ChatGPT replies, and sends `N` (or approved text) to the next role. When a conversation hits ChatGPT’s length limit it can auto-renew: open a new Elysia-project chat, paste the matching file from `agent_instructions/`, rename, pin, and continue. The old conversation is retained. If the project-specific New Chat control, fresh composer, or prompt delivery cannot be verified, renewal pauses without overwriting an existing chat.

Ordinary NEXT handoffs run automatically under #11. Actual approval requests and STOP require operator attention; the Approve button sends text only after confirmation. A saved automatic-approval setting from an older build is ignored.

**Pause** is durable: restarting the relay does not restart an explicitly paused session. Only **Start** restores run intent. Pending delivery and unresolved attention are preserved; Check Now, Approve, delivery resolution and auto-renew cannot bypass a manual pause. Start after a manual answer requires a new reply in the original chat before dismissing approval/STOP attention. Protected approval/STOP/NONE/format attention stays attached to its original conversation and reply, even if its window is closed. Reopen that conversation to continue; a different tab of the same conversation is allowed, but two roles cannot share one conversation. Legacy unidentified attention cannot safely be reassigned. Delivery confirmation requires a new user-message count with matching text in the original conversation. A changing generic DOM turn key or an older N is not a receipt; unavailable or incompatible evidence leaves the handoff unresolved. An uncertain delivery still requires confirmation. Its original conversation and receipt remain bound across refresh, restart and renewal; reopen that chat rather than replacing it until the delivery is resolved. A confirmed not-delivered retry remains bound to the original chat. A previously running session recovers its existing journal on restart. Older state files cannot distinguish Pause from a crash, so the first launch after upgrade requires Start once.

This is **not** part of the Elysia runtime. It does not call models or GitHub APIs itself.

## Setup

1. Run `install.bat` once (Playwright Python package + desktop shortcuts).
2. Start **Relay Browser**, sign into ChatGPT, open/pin the five role chats.
3. Start **Five-Agent Relay**, assign windows, press **Start**.

The DevTools endpoint is not an authentication boundary: keep it on loopback and use the dedicated profile only on a trusted PC. Close the relay browser when finished. Do not expose port 9222 through a proxy, tunnel, or firewall exception. The browser profile, state and logs can contain private chat identifiers or diagnostics; never commit them. The installer may need network access for Playwright; tests below use synthetic data only.

## Tests

```bat
python test_logic.py
python test_relay.py
```

`test_logic.py` needs no browser. `test_relay.py` needs Playwright Chromium.

## Runtime files (local only)

Ignored by git: `relay_state.json`, `relay.log`, lock files. Browser profile lives under `%LOCALAPPDATA%\FiveAgentRelay\`.

### Full chat while approving

If an explicit approval has **never been attempted** and the destination is full, the relay cancels it and stops. Set up a fresh chat for the same role, select it, and click **Replace Chat**. This records the old cancelled request and binds the new chat without sending anything. Give the replacement chat your instructions manually, wait for a new reply, then press **Start**. This exception does not apply to ordinary STOP, outstanding approval requests, or uncertain deliveries. Previously cancelled requests without a recorded cancellation cannot safely be inferred from a legacy STOP.
