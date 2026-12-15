"""
Fast pure-logic checks (no Chromium). Run: python test_logic.py
"""
import json
import os
import tempfile
from importlib.machinery import SourceFileLoader
from types import SimpleNamespace
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
RELAY = os.path.join(HERE, "relay.pyw")
if not os.path.isfile(RELAY):
    RELAY = os.path.join(HERE, "relay.pyw")
relay = SourceFileLoader("relay_logic", RELAY).load_module()


def check(name, cond):
    if not cond:
        raise AssertionError(name)
    print("ok", name)


def main():
    c = relay.classify
    check("next", c("work\nNEXT: TEST") == {"kind": "next", "role": "TEST"})
    check("soft approval", c("Needs operator approval.\nNEXT: TEST")["kind"] == "approval")
    check("negated approval",
          c("No additional operator approval is required.\nNEXT: 5 ORCHESTRATOR")
          == {"kind": "next", "role": "ORCHESTRATOR"})

    check("STOP overrides approval",
          c("STATUS: NEED YOUR APPROVAL\nSTATUS: STOP\nNEXT: TEST")["kind"] == "stop")
    check("STOP overrides soft approval",
          c("Please approve.\nSTATUS: STOP\nNEXT: TEST")["kind"] == "stop")

    check("same_chat by cid",
          relay.same_chat("https://chatgpt.com/c/abc", "https://chatgpt.com/g/x/c/abc"))
    check("handled_key prefers cid",
          relay.handled_key("https://chatgpt.com/c/abc-123", "r1") == "abc-123|r1")
    check("normalize merges url+cid",
          relay.normalize_handled([
              "https://chatgpt.com/c/abc-123|r1",
              "abc-123|r1",
              "https://chatgpt.com/c/abc-123|r2",
          ]) == ["abc-123|r1", "abc-123|r2"])

    retired = relay.prune_retired({"FIX": [f"c{i}" for i in range(50)]})
    check("retired capped", len(retired["FIX"]) == relay.MAX_RETIRED_PER_ROLE)

    tmp = tempfile.mkdtemp()
    relay.STATE_FILE = os.path.join(tmp, "state.json")
    relay.LOG_FILE = os.path.join(tmp, "relay.log")
    bad = os.path.join(tmp, "state.json")
    with open(bad, "w", encoding="utf-8") as f:
        f.write("{not-json")
    s = relay.load_state()
    check("corrupt state -> defaults", s["stage"]["active"] is None)
    check("corrupt backup kept", os.path.isfile(bad + ".corrupt.bak"))

    s["auto_approve"] = True  # legacy state cannot restore approval authority
    s["attention"] = {"kind": "full", "reason": "full", "resume": "pin", "role": "FIX"}
    s["stage"]["handled"] = ["https://chatgpt.com/c/zz|id1"]
    relay.save_state(s)
    loaded = relay.load_state()
    check("attention persists", loaded["attention"]["kind"] == "full")
    check("handled normalized on save", loaded["stage"]["handled"] == ["zz|id1"])
    check("version stamped", loaded["version"] == relay.STATE_VERSION)
    check("legacy auto-approval disabled", loaded["auto_approve"] is False)
    check("default auto-approval disabled", relay.default_state()["auto_approve"] is False)
    test_safe_renewal()
    test_legacy_pending()

    # Soft rotate: write a tiny log then force size check path exists
    with open(relay.LOG_FILE, "w", encoding="utf-8") as f:
        f.write("x" * 10)
    relay.log("hello")
    check("log appends", os.path.getsize(relay.LOG_FILE) > 10)

    print("\nAll logic checks passed.")


def test_safe_renewal():
    old = "https://chatgpt.com/c/old-fix"
    new = "https://chatgpt.com/c/new-fix"
    prompt = "Synthetic role setup"
    for mode in ("healthy", "same_chat", "draft", "wrong_role", "unconfirmed"):
        page = SimpleNamespace(url=old, is_closed=lambda: False)
        worker = relay.Worker.__new__(relay.Worker)
        worker.pages = {"FIX": page}
        worker.state = {"urls": {"FIX": old if mode != "wrong_role" else new}}
        worker.status = lambda *a: None
        events = []
        def start(p):
            if mode != "same_chat":
                p.url = "https://chatgpt.com/g/elysia"
            return True
        def send(p, text, **kwargs):
            events.append("send")
            p.url = new
        worker.start_new_chat = start
        worker.type_and_send = send
        worker.wait_prompt_answered = lambda *a: (mode != "unconfirmed", "")
        worker.rename_chat = lambda *a: events.append("rename")
        worker.pin_current_chat = lambda *a: events.append("pin")
        worker.mark_retired = lambda *a: events.append("retire")
        worker.adopt_page = lambda *a: events.append("adopt") or True
        def snap(p):
            return {"full": p.url == old, "composer": True, "id": None,
                    "draft": "operator draft" if mode == "draft" else "",
                    "signed_out": False, "generating": False, "loading": False}
        with patch.object(relay, "load_agent_prompt", return_value=prompt), \
             patch.object(relay, "snapshot", side_effect=snap), \
             patch.object(relay, "count_user", return_value=0), \
             patch.object(relay, "last_user_text", return_value=prompt), \
             patch.object(relay, "log"):
            try:
                result = worker.renew_full_chat("FIX")
            except relay.Attention:
                result = False
        if mode == "healthy":
            check("renew preserves old and adopts fresh", result and events ==
                  ["send", "rename", "pin", "retire", "adopt"])
        elif mode == "unconfirmed":
            check("uncertain renewal stops without resend", not result and events == ["send"])
        else:
            check("renew refuses " + mode, not result and not events)


def test_legacy_pending():
    for pending_state in ("queued", "sending", "unconfirmed"):
        worker = relay.Worker.__new__(relay.Worker)
        p = relay.new_pending("ORCHESTRATOR", "ORCHESTRATOR", "reply")
        p.update(approval=True, auto=True, state=pending_state)
        worker.state = {"stage": {"pending": p}}
        worker.save = lambda: None
        worker.page_for = lambda *a: (_ for _ in ()).throw(AssertionError("browser access"))
        try:
            worker.deliver()
        except relay.Attention as exc:
            check("legacy approval halted: " + pending_state,
                  exc.kind == "stop" and worker.state["stage"]["pending"] is None)
        else:
            raise AssertionError("legacy approval was not halted")


if __name__ == "__main__":
    main()
