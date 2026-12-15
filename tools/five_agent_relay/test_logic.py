"""
Fast pure-logic checks (no Chromium). Run: python test_logic.py
"""
import json
import os
import tempfile
import queue
import sys
from contextlib import nullcontext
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
    test_durable_pause()
    test_delivery_identity()
    test_protected_role_identity()
    test_cancelled_full_approval_recovery()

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
                  ["send", "rename", "pin", "adopt"])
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



def test_durable_pause():
    def restart():
        w = relay.Worker(queue.Queue())
        w.refresh_tabs = lambda: None
        w.cmds.put(("refresh",))
        w.cmds.put(("quit",))
        observed = []
        w.tick = lambda: observed.append(w.running and w.paused is None)
        api = SimpleNamespace(sync_playwright=lambda: nullcontext(None))
        with patch.dict(sys.modules, {"playwright": SimpleNamespace(sync_api=api),
                                      "playwright.sync_api": api}):
            w.run()
        return w, observed

    for pending_state in (None, "queued", "sending", "unconfirmed"):
        for attention in (None, "approval", "stop", "delivery", "full"):
            s = relay.default_state()
            s["run_enabled"] = True
            st = s["stage"]
            st["active"] = "FIX"
            st["baseline"] = "r1"
            st["handled"] = ["old|r1"]
            if pending_state:
                st["pending"] = relay.new_pending("TEST", "FIX", "r1")
                st["pending"]["state"] = pending_state
            if attention:
                s["attention"] = {"kind": attention, "reason": "needs attention",
                                  "resume": "resolve", "role": "FIX"}
            relay.save_state(s)
            w = relay.Worker(queue.Queue())
            expected_attention = w.state["attention"]
            w.pause_by_user()
            w2, observed = restart()
            check("pause restart " + str((pending_state, attention)),
                  w2.state["run_enabled"] is False and observed == [False] and not w2.running
                  and w2.state["attention"] == expected_attention
                  and w2.state["stage"] == st)
            with patch.object(w2, "step_guarded", side_effect=AssertionError("unexpected send")), \
                 patch.object(w2, "auto_replace", side_effect=AssertionError("unexpected renewal")):
                w2.check_now(1)
                w2.approve()
                w2.resolve_delivery(False)
                w2.retry_full()
            check("paused actions preserve journal " + str((pending_state, attention)),
                  w2.state["stage"] == st and w2.state["attention"] == expected_attention
                  and not w2.running)

    s = relay.default_state()
    s["stage"]["active"] = "FIX"
    s["stage"]["pending"] = relay.new_pending("TEST", "FIX", "r1")
    s["run_enabled"] = True
    relay.save_state(s)
    w, observed = restart()
    check("running crash resumes", observed == [True] and w.running)
    w.pause_by_user()
    w, observed = restart()
    w.pages = {role: object() for role in relay.ROLES}
    w.begin(1)
    check("explicit Start resumes existing journal", w.running and w.state["run_enabled"]
          and w.state["stage"]["pending"] == s["stage"]["pending"])
    w, observed = restart()
    check("explicit Start persists across crash", observed == [True])
    legacy = dict(s)
    legacy.pop("run_enabled")
    with open(relay.STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(legacy, f)
    w, observed = restart()
    check("legacy ambiguous intent stays stopped", observed == [False] and not w.running)
    relay.save_state(relay.default_state())
    w, observed = restart()
    check("fresh relay stays stopped", observed == [False] and not w.running)

    # Explicit Start alone must not erase a still-unanswered approval or STOP.
    for kind in ("approval", "stop"):
        s = relay.default_state()
        s["stage"]["active"] = "FIX"
        s["stage"]["baseline"] = "r1"
        s["urls"]["FIX"] = "https://chatgpt.com/c/old"
        s["attention"] = {"kind": kind, "reason": "needs attention",
                          "resume": "resolve", "role": "FIX"}
        relay.save_state(s)
        w, _ = restart()
        w.pages = {role: SimpleNamespace(url="https://chatgpt.com/c/" + ("old" if role == "FIX" else role.lower()),
                                         is_closed=lambda: False) for role in relay.ROLES}
        with patch.object(relay, "is_generating", return_value=False), \
             patch.object(relay, "last_message", return_value=("r1", "old")):
            w.begin(1)
        check("Start preserves unanswered " + kind, w.paused.kind == kind
              and w.state["attention"]["chat"] == s["urls"]["FIX"] and w.state["run_enabled"])
        with patch.object(relay, "is_generating", return_value=False), \
             patch.object(relay, "last_message", return_value=("r2", "new")):
            w.begin(1)
        check("Start after fresh reply clears " + kind, w.paused is None
              and w.state["attention"] is None and w.running)



def test_delivery_identity():
    old = "https://chatgpt.com/c/test-old"
    fresh = "https://chatgpt.com/c/test-new"
    source = "https://chatgpt.com/c/fix-old"
    for phase in ("queued", "sending", "unconfirmed"):
        s = relay.default_state()
        s["run_enabled"] = True
        s["urls"] = {"FIX": source, "TEST": old}
        st = s["stage"]
        st["active"] = "FIX"
        p = relay.new_pending("TEST", "FIX", "source-reply")
        p["state"] = phase
        if phase != "queued":
            p["dest_before"] = {"reply_id": "before", "user_count": 3, "turn_key": "key"}
        st["pending"] = p
        relay.save_state(s)
        w = relay.Worker(queue.Queue())
        new_page = SimpleNamespace(url=fresh, is_closed=lambda: False)
        source_page = SimpleNamespace(url=source, is_closed=lambda: False)
        w.pages = {"FIX": source_page, "TEST": new_page}
        w.read_all_windows = lambda: [{"title": "2 TEST", "href": fresh, "page": new_page}]
        w.page_ready = w.wait_page_ready = lambda *a: (True, "")
        w.ensure_browser = lambda *a, **k: True
        w.chatgpt_pages = lambda: [source_page, new_page]
        observed = []
        w.deliver = lambda: observed.append(w.page_for("TEST").url)
        w.step_guarded()
        reloaded = relay.load_state()
        if phase == "queued":
            check("queued may move", observed == [fresh] and reloaded["urls"]["TEST"] == fresh
                  and reloaded["stage"]["pending"]["state"] == "queued"
                  and reloaded["retired"]["TEST"] == ["test-old"])
        else:
            check("uncertain original retained " + phase, not observed
                  and w.paused.kind == "delivery" and reloaded["urls"]["TEST"] == old
                  and reloaded["stage"]["pending"] == p and not reloaded["retired"])
            w2 = relay.Worker(queue.Queue())
            w2.pages = {"TEST": new_page}
            w2.ensure_browser = lambda *a, **k: True
            w2.chatgpt_pages = lambda: [new_page]
            check("automatic renewal refuses locked destination " + phase,
                  not w2.auto_replace("TEST") and not w2.renew_full_chat("TEST"))
            try:
                w2.bind("TEST", new_page)
            except relay.Attention:
                pass
            else:
                raise AssertionError("locked direct bind succeeded")
            original_page = SimpleNamespace(url=old, is_closed=lambda: False)
            w2.chatgpt_pages = lambda: [new_page, original_page]
            check("same conversation rematches " + phase, w2.page_for("TEST") is original_page)
            check("source lock retained " + phase, w2.locked_chat("FIX") == source)
            check("journal still unchanged " + phase, relay.load_state()["stage"]["pending"] == p)



def test_protected_role_identity():
    old = "https://chatgpt.com/c/fix-old"
    new = "https://chatgpt.com/c/unrelated"
    original_reply = "approval-old"
    def page(url):
        return SimpleNamespace(url=url, is_closed=lambda: False)
    for kind in relay.PROTECTED_ATTENTION:
        s = relay.default_state()
        s["run_enabled"] = True
        s["urls"]["FIX"] = old
        s["stage"].update(active="FIX", baseline=original_reply)
        s["stage"]["handled"] = ["fix-old|" + original_reply]
        s["attention"] = {"kind": kind, "reason": "protected", "resume": "answer", "role": "FIX"}
        relay.save_state(s)
        w = relay.Worker(queue.Queue())
        w.tabs = {"unrelated": page(new)}
        w.choose("FIX", "unrelated")
        saved = relay.load_state()
        check("protected missing role cannot rebind " + kind,
              saved["urls"]["FIX"] == old and saved["stage"]["baseline"] == original_reply
              and saved["attention"]["chat"] == old and not saved["retired"])
        w.approve()
        check("missing chat cannot queue approval " + kind, w.state["stage"]["pending"] is None)
        same = page("https://chatgpt.com/g/project/c/fix-old")
        w.tabs["original"] = same
        w.choose("FIX", "original")
        check("same ID rematch preserves attention " + kind, w.pages["FIX"] is same
              and w.state["attention"]["reply_id"] == original_reply)
        if kind == "approval":
            w.step_guarded = lambda: None
            with patch.object(relay, "is_generating", return_value=False), \
                 patch.object(relay, "last_message", return_value=(original_reply, "approval")):
                w.approve()
            pending = relay.load_state()["stage"]["pending"]
            check("valid approval keeps original identity", pending["source_reply_id"] == original_reply
                  and pending["dest_chat"] == old and pending["source_chat"] == old)
    relay.save_state(relay.default_state())
    w = relay.Worker(queue.Queue())
    w.bind("FIX", page(old))
    try:
        w.bind("TEST", page("https://chatgpt.com/g/project/c/fix-old"))
    except relay.Attention:
        pass
    else:
        raise AssertionError("duplicate conversation accepted")
    check("duplicate tabs rejected", "TEST" not in relay.load_state()["urls"])
    w.bind("TEST", page(new))
    check("distinct tabs accepted", relay.load_state()["urls"]["TEST"] == new)



def test_cancelled_full_approval_recovery():
    old = "https://chatgpt.com/c/full-fix"
    new = "https://chatgpt.com/c/new-fix"
    def page(url):
        return SimpleNamespace(url=url, is_closed=lambda: False)
    for previously_uncertain in (False, True):
        s = relay.default_state()
        s["run_enabled"] = True
        s["urls"]["FIX"] = old
        s["stage"].update(active="FIX", baseline="approval-reply")
        pending = relay.new_pending("FIX", "FIX", "approval-reply")
        pending.update(approval=True, text=relay.APPROVE_TEXT, source_chat=old, dest_chat=old)
        if previously_uncertain:
            pending["own_draft_ok"] = True
        s["stage"]["pending"] = pending
        relay.save_state(s)
        w = relay.Worker(queue.Queue())
        w.pages = {"FIX": page(old)}
        w.page_for = lambda role: w.pages[role]
        w.check_flags = lambda *a: None
        w._step = w.deliver
        w.type_and_send = lambda *a: (_ for _ in ()).throw(AssertionError("unexpected send"))
        with patch.object(relay, "snapshot", return_value={"full": True, "loading": False, "generating": False}), \
             patch.object(relay, "stop_visible", return_value=False):
            w.step_guarded()
        w = relay.Worker(queue.Queue())
        fresh = page(new)
        w.tabs = {"fresh": fresh}
        w.choose("FIX", "fresh")
        if previously_uncertain:
            check("uncertain approval cannot be replaced",
                  w.state["stage"]["pending"] == pending and w.state["urls"]["FIX"] == old
                  and not w.staged and w.paused.kind == "delivery")
            continue
        check("cancelled full approval persisted",
              w.state["stage"]["pending"] is None and w.cancelled_full_for("FIX")
              and w.state["urls"]["FIX"] == old and w.staged == {"FIX": "fresh"})
        w.refresh_tabs = lambda: None
        w.begin(1)
        check("Start alone cannot transfer cancelled approval", w.state["urls"]["FIX"] == old
              and w.state["stage"]["pending"] is None and not w.running)
        w.page_ready = lambda p: (True, "")
        with patch.object(relay, "last_message", return_value=("setup-reply", "setup")), \
             patch.object(relay, "is_generating", return_value=False):
            w.replace()
        w = relay.Worker(queue.Queue())
        check("explicit replacement retains cancelled evidence and remains stopped",
              w.state["urls"]["FIX"] == new and w.state["stage"]["pending"] is None
              and w.state["last_cancelled_approval"]["chat"] == old
              and w.state["last_cancelled_approval"]["reply_id"] == "approval-reply"
              and w.state["attention"]["chat"] == new and not w.state["run_enabled"])
        w.pages = {r: page(new if r == "FIX" else "https://chatgpt.com/c/" + r.lower())
                   for r in relay.ROLES}
        w.refresh_tabs = lambda: None
        with patch.object(relay, "is_generating", return_value=False), \
             patch.object(relay, "last_message", return_value=("setup-reply", "setup")):
            w.begin(1)
        check("setup reply alone cannot resume", w.paused is not None and w.state["stage"]["pending"] is None)
        with patch.object(relay, "is_generating", return_value=False), \
             patch.object(relay, "last_message", return_value=("manual-reply", "continue")):
            w.begin(1)
        check("fresh manual reply resumes without approval or extra N",
              w.running and w.paused is None and w.state["stage"]["pending"] is None
              and w.state["stage"]["baseline"] == "setup-reply")


if __name__ == "__main__":
    main()
