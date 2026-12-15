"""
Fast pure-logic checks (no Chromium). Run: python test_logic.py
"""
import json
import os
import tempfile
from importlib.machinery import SourceFileLoader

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

    s["attention"] = {"kind": "full", "reason": "full", "resume": "pin", "role": "FIX"}
    s["stage"]["handled"] = ["https://chatgpt.com/c/zz|id1"]
    relay.save_state(s)
    loaded = relay.load_state()
    check("attention persists", loaded["attention"]["kind"] == "full")
    check("handled normalized on save", loaded["stage"]["handled"] == ["zz|id1"])
    check("version stamped", loaded["version"] == relay.STATE_VERSION)

    # Soft rotate: write a tiny log then force size check path exists
    with open(relay.LOG_FILE, "w", encoding="utf-8") as f:
        f.write("x" * 10)
    relay.log("hello")
    check("log appends", os.path.getsize(relay.LOG_FILE) > 10)

    text, path, digest = relay.resolve_agent_prompt("FIX")
    check("resolve FIX prompt", bool(text) and path and digest)
    check("load FIX prompt", relay.load_agent_prompt("FIX") == text)

    print("\nAll logic checks passed.")


if __name__ == "__main__":
    main()
