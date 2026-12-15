"""
Runs the relay against a local mock chat page in a real Chromium (needs: pip install playwright
and a Playwright Chromium). Optional: you do not need this to use the relay.

    python test_relay.py
"""
import http.server
import json
import os
import queue
import sys
import tempfile
import threading
import time
import traceback
from importlib.machinery import SourceFileLoader

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
RELAY = os.path.join(HERE, "relay.pyw")
if not os.path.isfile(RELAY):
    RELAY = os.path.join(HERE, "relay.pyw")
HTML = open(os.path.join(HERE, "mock_chat.html"), "rb").read()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(HTML)

    def log_message(self, *a):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT = server.server_address[1]
BASE = f"http://127.0.0.1:{PORT}"
threading.Thread(target=server.serve_forever, daemon=True).start()

relay = SourceFileLoader("relay", RELAY).load_module()
relay.PAGE_URL_PATTERN = r"^http://127\.0\.0\.1:%d/" % PORT
relay.STABLE_GAP = 0.4
relay.CONFIRM_FIRST = 3.0
relay.CONFIRM_SECOND = 3.0
ROLES = relay.ROLES


class Crash(BaseException):
    """Simulates Windows closing the program (not caught by the relay's error handling)."""


class Env:
    def __init__(self, browser):
        self.browser = browser
        self.ctx = None

    def rig(self):
        if self.ctx:
            self.ctx.close()
            self.ctx = None
        tmp = tempfile.mkdtemp()
        relay.STATE_FILE = os.path.join(tmp, "state.json")
        relay.LOG_FILE = os.path.join(tmp, "relay.log")
        self.ctx = self.browser.new_context()
        pages = {}
        for role in ROLES:
            pg = self.ctx.new_page()
            pg.goto(f"{BASE}/c/{role.lower()}-1")
            pg.wait_for_selector("#editor")
            pages[role] = pg
        return pages

    def worker(self, pages, assign=True, auto=False):
        w = relay.Worker(queue.Queue())
        w.state["auto_approve"] = auto                 # inject legacy setting for regression tests
        w.browser = self.browser
        w.refresh_tabs()
        if assign:
            for role, pg in pages.items():
                label = next(l for l, p in w.tabs.items() if p is pg)
                w.choose(role, label)
        return w

    def close(self):
        if self.ctx:
            self.ctx.close()
            self.ctx = None


def idle(page, timeout=12):
    end = time.time() + timeout
    while time.time() < end:
        if page.evaluate("mock.pending") == 0:
            return
        time.sleep(0.1)
    raise AssertionError("the mock reply never finished")


def sub(page):
    return page.evaluate("mock.submitted")


def script(page, *replies):
    page.evaluate("r => { mock.script = r }", list(replies))


def statuses(w):
    out = []
    while not w.ui.empty():
        m = w.ui.get_nowait()
        if m[0] == "status":
            out.append(m[1])
    return out


def nobody_else_got_n(pg, allowed):
    for role in ROLES:
        if role not in allowed:
            assert sub(pg[role]) == [], f"{role} received {sub(pg[role])} but should not have"


def never_approved(pg):
    for role in ROLES:
        assert not any("approv" in s.lower() for s in sub(pg[role])), f"{role} was sent an approval"


# ---------------------------------------------------------------- tests
def t_parse_rules(env):
    c = relay.classify
    assert c("work\nNEXT: TEST") == {"kind": "next", "role": "TEST"}
    assert c("work\n**NEXT: TEST**\n\n") == {"kind": "next", "role": "TEST"}
    assert c("work\n_NEXT: FIX_") == {"kind": "next", "role": "FIX"}
    assert c("work\nNEXT: 3 INTEGRATE")["role"] == "INTEGRATE"
    assert c("work\nNEXT: NONE")["kind"] == "none"
    for bad in ["work\nNext: TEST", "work\nNEXT: test", "work\n> NEXT: FIX", "work\nNEXT: 2 INTEGRATE",
                "work\nNEXT: TEST now", "work\nNEXT: FIX\nThanks!", "NEXT: FIX\n\nplease review",
                "work\n- NEXT: TEST", "work\nNEXT:TEST", "work\nNEXT: 4 NONE"]:
        assert c(bad)["kind"] == "unrecognized", bad
    assert c("x\nSTATUS: NEED YOUR APPROVAL\nNEXT: TEST")["kind"] == "approval"
    assert c("x\nSTATUS: STOP\nNEXT: TEST")["kind"] == "stop"
    assert c("This needs operator approval first.\nNEXT: TEST")["kind"] == "approval"
    assert c("STATUS: BLOCKED\nNo additional operator approval is required.\nNEXT: 5 ORCHESTRATOR"
             ) == {"kind": "next", "role": "ORCHESTRATOR"}
    assert c("Approval is not required under #11.\nNEXT: 3 INTEGRATE")["role"] == "INTEGRATE"


def t_streaming_reply(env):
    pg = env.rig()
    w = env.worker(pg)
    script(pg["ORCHESTRATOR"], {"text": "Planning the work now with several careful words so the "
                                        "stream takes a while to finish.\nNEXT: FIX", "streamMs": 1800})
    w.begin(0.5)
    w.step_guarded()
    assert sub(pg["ORCHESTRATOR"]) == ["N"], "fresh start must send one N to ORCHESTRATOR"
    end = time.time() + 1.2
    while time.time() < end:
        w.step_guarded()
        assert sub(pg["FIX"]) == [], "handed off while the reply was still streaming"
        time.sleep(0.2)
    assert any("still responding" in s or "still changing" in s for s in statuses(w))
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert sub(pg["FIX"]) == ["N"] and w.state["stage"]["active"] == "FIX"
    nobody_else_got_n(pg, {"ORCHESTRATOR", "FIX"})


def t_streaming_without_stop_button(env):
    pg = env.rig()
    pg["ORCHESTRATOR"].evaluate("mock.showStop = false")        # Stop control is absent
    w = env.worker(pg)
    script(pg["ORCHESTRATOR"], {"text": "Working through the plan word by word without any stop "
                                        "control showing at all.\nNEXT: TEST", "streamMs": 1800})
    w.begin(0.5)
    w.step_guarded()
    end = time.time() + 1.2
    while time.time() < end:
        w.step_guarded()
        assert sub(pg["TEST"]) == [], "a missing Stop button alone must not count as finished"
        time.sleep(0.2)
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert sub(pg["TEST"]) == ["N"]


def t_stale_next_line(env):
    pg = env.rig()
    pg["FIX"].evaluate("mock.seed([{user:'earlier', assistant:'old notes\\nNEXT: TEST'}]);"
                       "mock.replyDelayMs = 2500")
    script(pg["ORCHESTRATOR"], "Dispatching.\nNEXT: FIX")
    script(pg["FIX"], "Examples of the format: NEXT: FIX\nNEXT: TEST (example only)\nAll finished.\n"
                      "NEXT: VERIFY")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert sub(pg["FIX"]) == ["N"]
    for _ in range(3):                      # FIX has not answered yet; its newest reply is the OLD one
        w.step_guarded()
    assert w.paused is None
    assert sub(pg["TEST"]) == [] and sub(pg["VERIFY"]) == [], "acted on a stale NEXT line"
    idle(pg["FIX"])
    w.step_guarded()
    assert sub(pg["VERIFY"]) == ["N"], "should follow the LAST line only"
    assert sub(pg["TEST"]) == []


def t_test_routes_back_to_fix(env):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], "Start with the tests.\nNEXT: TEST")
    script(pg["TEST"], "Two tests failed.\nNEXT: FIX")
    script(pg["FIX"], "Fixed both.\nNEXT: TEST")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert sub(pg["TEST"]) == ["N"]
    idle(pg["TEST"])
    w.step_guarded()
    assert sub(pg["FIX"]) == ["N"] and w.state["stage"]["active"] == "FIX"
    idle(pg["FIX"])
    w.step_guarded()
    assert sub(pg["TEST"]) == ["N", "N"] and w.state["stage"]["active"] == "TEST"
    nobody_else_got_n(pg, {"ORCHESTRATOR", "TEST", "FIX"})


def t_disagreement_to_orchestrator(env):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], "Integrate it.\nNEXT: INTEGRATE")
    script(pg["INTEGRATE"], "I disagree with the plan, the interface is wrong.\nNEXT: ORCHESTRATOR")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    idle(pg["INTEGRATE"])
    w.step_guarded()
    assert sub(pg["ORCHESTRATOR"]) == ["N", "N"] and w.state["stage"]["active"] == "ORCHESTRATOR"
    for _ in range(2):                       # its old "NEXT: INTEGRATE" must not fire again
        w.step_guarded()
    assert sub(pg["INTEGRATE"]) == ["N"]


def t_next_none_pauses_then_resumes(env):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], "All checks are green. Nothing left to do.\nNEXT: NONE")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert w.paused and w.paused.kind == "none" and "Nothing left" in w.paused.reason
    assert "next reply" in w.paused.resume and "no extra N" in w.paused.resume
    nobody_else_got_n(pg, {"ORCHESTRATOR"})
    pg["ORCHESTRATOR"].evaluate("mock.script.push('Resuming.\\nNEXT: TEST'); mock.userSays('please continue')")
    idle(pg["ORCHESTRATOR"])
    w.begin(0.5)
    w.step_guarded()
    assert sub(pg["TEST"]) == ["N"]
    assert sub(pg["ORCHESTRATOR"]) == ["N", "please continue"], "resume must not send an extra N"


def t_approval_request_pauses(env):
    cases = [("Need a decision before merging.\nSTATUS: NEED YOUR APPROVAL\nNEXT: TEST", "approval"),
             ("This change requires operator approval before it can merge.\nNEXT: TEST", "approval"),
             ("Stopping here.\nSTATUS: STOP\nNEXT: TEST", "stop")]
    for reply, kind in cases:
        pg = env.rig()
        script(pg["ORCHESTRATOR"], reply)
        w = env.worker(pg)
        w.begin(0.5)
        w.step_guarded()
        idle(pg["ORCHESTRATOR"])
        w.step_guarded()
        assert w.paused and w.paused.kind == kind, reply
        nobody_else_got_n(pg, {"ORCHESTRATOR"})
        never_approved(pg)
        w.step_guarded()                      # more polling must not change anything
        assert sub(pg["TEST"]) == []
        env.close()


def t_unsent_draft(env):
    pg = env.rig()
    pg["TEST"].evaluate("mock.type('half-written note')")
    script(pg["ORCHESTRATOR"], "Test it.\nNEXT: TEST")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert w.paused and w.paused.kind == "draft" and w.paused.role == "TEST"
    assert sub(pg["TEST"]) == []
    assert pg["TEST"].evaluate("mock.draft()") == "half-written note", "the draft must be preserved"
    pg["TEST"].evaluate("mock.type('')")
    w.check_now(0.5)
    assert sub(pg["TEST"]) == ["N"] and w.paused is None


def _crash_case(env, mode):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], "Go test.\nNEXT: TEST")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    orig_confirm, orig_type = relay.Worker.confirm_landed, relay.Worker.type_and_send

    def crash(*a, **k):
        raise Crash()

    def fill_then_crash(self, page, text, enter_only=False):
        relay.composer(page).fill(text)
        raise Crash()

    if mode == "after_enter":
        relay.Worker.confirm_landed = crash
    elif mode == "before_type":
        relay.Worker.type_and_send = crash
    else:
        relay.Worker.type_and_send = fill_then_crash
    try:
        try:
            w.step_guarded()
        except Crash:
            pass
    finally:
        relay.Worker.confirm_landed, relay.Worker.type_and_send = orig_confirm, orig_type
    saved = json.load(open(relay.STATE_FILE))
    assert saved["stage"]["pending"]["state"] == "sending", "the send must be journaled first"
    w2 = env.worker(pg, assign=False)              # "restart": chats are found again by URL
    assert len(w2.pages) == 5
    w2.begin(0.5)
    w2.step_guarded()
    return pg, w2


def t_restart_after_enter(env):
    pg, w2 = _crash_case(env, "after_enter")
    assert sub(pg["TEST"]) == ["N"] and w2.state["stage"]["active"] == "TEST" and w2.paused is None
    for _ in range(2):
        w2.check_now(0.5)
    assert sub(pg["TEST"]) == ["N"], "must not send a second N after confirming the first landed"


def t_restart_before_typing(env):
    pg, w2 = _crash_case(env, "before_type")
    assert w2.paused and w2.paused.kind == "delivery" and sub(pg["TEST"]) == []
    w2.resolve_delivery(False)                      # operator: "it did not arrive"
    w2.step_guarded()
    assert sub(pg["TEST"]) == ["N"]


def t_restart_after_fill_before_enter(env):
    pg, w2 = _crash_case(env, "after_fill")
    assert w2.paused and w2.paused.kind == "delivery" and sub(pg["TEST"]) == []
    w2.resolve_delivery(False)
    w2.step_guarded()
    assert sub(pg["TEST"]) == ["N"], "its own typed N must be submitted once, not typed twice"


def t_duplicates_and_second_copy(env):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], "Test it.\nNEXT: TEST")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    for _ in range(3):
        w.step_guarded()
    w.cmds.put(("check", 0.5))
    w.cmds.put(("check", 0.5))                      # "double-click" Check Now
    while not w.cmds.empty():
        w.handle(w.cmds.get())
    assert sub(pg["TEST"]) == ["N"], "repeated checks sent more than one N"
    assert relay.acquire_single_instance() is True
    assert relay.acquire_single_instance() is False, "a second copy must be refused"


def t_full_chat_then_replace(env):
    pg = env.rig()
    pg["INTEGRATE"].evaluate("mock.setFull(true)")
    script(pg["ORCHESTRATOR"], "Needs integration.\nNEXT: INTEGRATE")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert w.paused and w.paused.kind == "full" and w.paused.role == "INTEGRATE"
    assert sub(pg["INTEGRATE"]) == []
    newp = env.ctx.new_page()
    newp.goto(f"{BASE}/c/integrate-2")
    newp.wait_for_selector("#editor")
    script(newp, "Ready for work.\nNEXT: NONE", "Integrated.\nNEXT: VERIFY")
    newp.evaluate("mock.userSays('AGENT PROMPT')")  # the operator pastes the agent prompt
    idle(newp)
    w.refresh_tabs()
    label = next(l for l, p in w.tabs.items() if p is newp)
    w.choose("INTEGRATE", label)
    w.replace()                                     # binds the new chat and continues
    w.step_guarded()
    assert sub(newp) == ["AGENT PROMPT", "N"], sub(newp)
    assert sub(pg["INTEGRATE"]) == [], "the full chat must not be touched"
    assert w.paused is None and w.state["stage"]["active"] == "INTEGRATE"
    idle(newp)
    w.step_guarded()
    assert sub(pg["VERIFY"]) == ["N"], "the prompt reply's NEXT: NONE must not have been acted on"


def t_unrecognized_format(env):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], "Done with the plan.\nNext: TEST")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert w.paused and w.paused.kind == "format"
    nobody_else_got_n(pg, {"ORCHESTRATOR"})


def t_signed_out(env):
    pg = env.rig()
    pg["ORCHESTRATOR"].evaluate("mock.setSignedOut(true)")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    assert w.paused and w.paused.kind == "signedout" and sub(pg["ORCHESTRATOR"]) == []


def t_send_button_fallback(env):
    pg = env.rig()
    pg["TEST"].evaluate("mock.enterSends = false")
    script(pg["ORCHESTRATOR"], "Test it.\nNEXT: TEST")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert sub(pg["TEST"]) == ["N"] and w.paused is None


def t_wrong_window_is_never_used(env):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], "Test it.\nNEXT: TEST")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    pg["TEST"].goto(f"{BASE}/c/some-other-chat")      # TEST's window now shows a different chat
    w.step_guarded()
    assert w.paused and w.paused.kind == "changed" and w.paused.role == "TEST"
    assert sub(pg["TEST"]) == []


# ---------------------------------------------------------------- approval button
def _approval_pause(env, replies):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], *replies)
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    return pg, w


APPROVAL_REPLY = "Need a decision before merging.\nSTATUS: NEED YOUR APPROVAL\nNEXT: TEST"


def t_approve_button(env):
    pg, w = _approval_pause(env, [APPROVAL_REPLY, "Approval received, continuing.\nNEXT: TEST"])
    assert w.paused.kind == "approval" and w.paused.role == "ORCHESTRATOR"
    assert sub(pg["ORCHESTRATOR"]) == ["N"], "nothing may be approved before the operator clicks"
    w.approve()
    assert sub(pg["ORCHESTRATOR"]) == ["N", relay.APPROVE_TEXT] and sub(pg["TEST"]) == []
    assert w.paused is None
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert sub(pg["TEST"]) == ["N"], "continues from the NEW reply, not the old NEXT line"
    w.approve()                                       # nothing is waiting any more
    assert sub(pg["ORCHESTRATOR"]) == ["N", relay.APPROVE_TEXT]


def t_approve_refused_on_stop(env):
    pg, w = _approval_pause(env, ["Stopping here.\nSTATUS: STOP\nNEXT: TEST"])
    assert w.paused.kind == "stop"
    w.approve()
    assert sub(pg["ORCHESTRATOR"]) == ["N"] and w.paused.kind == "stop"


def t_approve_blocked_by_draft(env):
    pg, w = _approval_pause(env, [APPROVAL_REPLY])
    pg["ORCHESTRATOR"].evaluate("mock.type('my own words')")
    w.approve()
    assert w.paused.kind == "draft" and sub(pg["ORCHESTRATOR"]) == ["N"]
    assert pg["ORCHESTRATOR"].evaluate("mock.draft()") == "my own words"
    pg["ORCHESTRATOR"].evaluate("mock.type('')")
    w.check_now(0.5)
    assert sub(pg["ORCHESTRATOR"]) == ["N", relay.APPROVE_TEXT]


def t_approve_restart_after_enter(env):
    pg, w = _approval_pause(env, [APPROVAL_REPLY])
    orig = relay.Worker.confirm_landed

    def crash(*a, **k):
        raise Crash()

    relay.Worker.confirm_landed = crash
    try:
        try:
            w.approve()
        except Crash:
            pass
    finally:
        relay.Worker.confirm_landed = orig
    w2 = env.worker(pg, assign=False)
    w2.begin(0.5)
    w2.step_guarded()
    for _ in range(2):
        w2.check_now(0.5)
    assert sub(pg["ORCHESTRATOR"]) == ["N", relay.APPROVE_TEXT], sub(pg["ORCHESTRATOR"])


# ---------------------------------------------------------------- fresh pinned chat
def _full_integrate(env):
    pg = env.rig()
    pg["INTEGRATE"].evaluate("mock.setFull(true)")
    script(pg["ORCHESTRATOR"], "Needs integration.\nNEXT: INTEGRATE")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert w.paused and w.paused.kind == "full" and w.paused.role == "INTEGRATE"
    return pg, w


def _chat(env, path, prompt, *later_replies):
    p = env.ctx.new_page()
    p.goto(BASE + path)
    p.wait_for_selector("#editor")
    if prompt:
        script(p, "Ready.\nNEXT: NONE", *later_replies)
        p.evaluate("mock.userSays('AGENT PROMPT')")
        idle(p)
    return p


def _pin(pg, *items):
    entries = ",".join("{title:'%s',href:'%s'}" % i for i in items)
    pg["INTEGRATE"].evaluate("mock.setPinned([%s])" % entries)


def t_auto_replace_from_pinned(env):
    pg, w = _full_integrate(env)
    _pin(pg, ("3 INTEGRATE", "/c/integrate-1"), ("5 ORCHESTRATOR", "/c/orchestrator-1"))
    w.tick()                                          # only the full chat is pinned: keep waiting
    assert w.paused.kind == "full" and sub(pg["INTEGRATE"]) == []
    _chat(env, "/c/integrate-2", True, "Integrated.\nNEXT: VERIFY")
    _pin(pg, ("3 INTEGRATE", "/c/integrate-1"), ("3 INTEGRATE", "/c/integrate-2"))
    w.full_retry_at = 0
    w.tick()                                          # reloads the full window, then reads pins
    bound = w.pages["INTEGRATE"]
    assert w.paused is None and bound.url.endswith("/c/integrate-2")
    assert sub(bound) == ["AGENT PROMPT", "N"], sub(bound)
    assert len([p for p in env.ctx.pages if not p.is_closed()]) == 6, \
        "the temporary inspection tab must be closed"
    idle(bound)
    w.step_guarded()
    assert sub(pg["VERIFY"]) == ["N"], "the prompt reply's NEXT: NONE must not be acted on"
    w.full_retry_at = 0
    w.tick()
    assert sub(bound) == ["AGENT PROMPT", "N"]


def t_full_reload_sees_renewed_pin(env):
    """A renewed pin is picked up only after the maxed window is refreshed."""
    pg, w = _full_integrate(env)
    _chat(env, "/c/integrate-2", True, "Integrated.\nNEXT: VERIFY")
    # Stale sidebar DOM still shows only the old pin...
    pg["INTEGRATE"].evaluate("mock.setPinned([{title:'3 INTEGRATE',href:'/c/integrate-1'}])")
    # ...but after reload the renewed pin list is what the sidebar would show.
    pg["INTEGRATE"].evaluate(
        "sessionStorage.setItem('mockPinned', JSON.stringify({"
        "items:[{title:'3 INTEGRATE',href:'/c/integrate-1'},"
        "{title:'3 INTEGRATE',href:'/c/integrate-2'}], showHeading:true}))")
    w.retry_full()
    bound = w.pages["INTEGRATE"]
    assert w.paused is None and bound.url.endswith("/c/integrate-2")
    assert sub(bound) == ["AGENT PROMPT", "N"], sub(bound)


def t_auto_replace_waits_for_agent_prompt(env):
    pg, w = _full_integrate(env)
    fresh = _chat(env, "/c/integrate-2", False)       # a cleared chat, prompt not pasted yet
    _pin(pg, ("3 INTEGRATE", "/c/integrate-1"), ("3 INTEGRATE", "/c/integrate-2"))
    w.retry_full()
    assert w.paused.kind == "full" and pg["INTEGRATE"].url.endswith("/c/integrate-1")
    assert sub(pg["INTEGRATE"]) == [] and sub(fresh) == []
    assert "no reply yet" in " ".join(statuses(w))
    fresh.evaluate("mock.script = ['Ready.\\nNEXT: NONE']; mock.userSays('AGENT PROMPT')")
    idle(fresh)
    w.retry_full()
    bound = w.pages["INTEGRATE"]
    assert w.paused is None and bound is fresh and sub(bound) == ["AGENT PROMPT", "N"]


def t_auto_replace_ambiguous(env):
    pg, w = _full_integrate(env)
    _chat(env, "/c/integrate-2", True)
    _chat(env, "/c/integrate-3", True)
    _pin(pg, ("3 INTEGRATE", "/c/integrate-2"), ("3 INTEGRATE", "/c/integrate-3"))
    w.retry_full()
    assert w.paused.kind == "sidebar" and pg["INTEGRATE"].url.endswith("/c/integrate-1")


def t_auto_replace_strict_titles_without_pinned_heading(env):
    pg, w = _full_integrate(env)
    _chat(env, "/c/integrate-3", True)
    pg["INTEGRATE"].evaluate("mock.setPinned([{title:'Integrate PR notes',href:'/c/notes-1'},"
                             "{title:'3 INTEGRATE',href:'/c/integrate-3'}], false)")
    w.retry_full()
    bound = w.pages["INTEGRATE"]
    assert w.paused is None and bound.url.endswith("/c/integrate-3")
    assert sub(bound) == ["AGENT PROMPT", "N"]


def t_window_refresh_adopts_new_chat(env):
    """Operator refreshes the named window onto a new chat; relay adopts without Replace Chat."""
    pg, w = _full_integrate(env)
    # Same physical role window is navigated to the new conversation (operator refresh),
    # with the agent prompt already pasted and answered there.
    pg["INTEGRATE"].goto(f"{BASE}/c/integrate-2")
    pg["INTEGRATE"].wait_for_selector("#editor")
    script(pg["INTEGRATE"], "Ready.\nNEXT: NONE", "Integrated.\nNEXT: VERIFY")
    pg["INTEGRATE"].evaluate("mock.userSays('AGENT PROMPT')")
    idle(pg["INTEGRATE"])
    pg["INTEGRATE"].evaluate("document.title = '3 INTEGRATE'")
    _pin(pg, ("3 INTEGRATE", "/c/integrate-1"), ("3 INTEGRATE", "/c/integrate-2"))
    w.full_retry_at = 0
    w.tick()
    assert w.paused is None, w.paused.reason if w.paused else None
    assert pg["INTEGRATE"].url.endswith("/c/integrate-2")
    assert w.state["urls"]["INTEGRATE"].endswith("/c/integrate-2")
    assert sub(pg["INTEGRATE"]) == ["AGENT PROMPT", "N"], sub(pg["INTEGRATE"])
    idle(pg["INTEGRATE"])
    w.step_guarded()
    assert sub(pg["VERIFY"]) == ["N"]


def t_step_adopts_when_active_window_refreshed(env):
    """While waiting on a reply, a mid-run window refresh to a new same-name chat is adopted."""
    pg = env.rig()
    script(pg["ORCHESTRATOR"], "Needs a fix.\nNEXT: FIX")
    script(pg["FIX"], "Working.\nNEXT: TEST")
    w = env.worker(pg)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert sub(pg["FIX"]) == ["N"] and w.state["stage"]["active"] == "FIX"
    # Operator refreshes the FIX window onto a new chat and pastes the agent prompt.
    pg["FIX"].goto(f"{BASE}/c/fix-2")
    pg["FIX"].wait_for_selector("#editor")
    script(pg["FIX"], "Ready.\nNEXT: NONE", "Fresh fix done.\nNEXT: TEST")
    pg["FIX"].evaluate("mock.userSays('AGENT PROMPT')")
    idle(pg["FIX"])
    pg["FIX"].evaluate("document.title = '1 FIX'")
    w.step_guarded()
    assert w.state["urls"]["FIX"].endswith("/c/fix-2"), w.state["urls"]["FIX"]
    assert sub(pg["FIX"]) == ["AGENT PROMPT", "N"], sub(pg["FIX"])
    idle(pg["FIX"])
    w.step_guarded()
    assert sub(pg["TEST"]) == ["N"]


# ---------------------------------------------------------------- automatic approval
def _auto_run(env, replies, auto=True):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], *replies)
    w = env.worker(pg, auto=auto)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    return pg, w


def t_legacy_auto_approve_never_sends(env):
    pg, w = _auto_run(env, [APPROVAL_REPLY], auto=True)
    assert w.paused and w.paused.kind == "approval"
    assert sub(pg["ORCHESTRATOR"]) == ["N"]
    never_approved(pg)
    assert sub(pg["TEST"]) == []


def t_auto_approve_cannot_be_enabled(env):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], APPROVAL_REPLY)
    w = env.worker(pg, auto=True)
    w.handle(("auto", True))
    assert w.state["auto_approve"] is False
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    assert w.paused.kind == "approval"
    never_approved(pg)


def t_approval_pauses_other_roles(env):
    pg = env.rig()
    script(pg["ORCHESTRATOR"], "Integrate it.\nNEXT: INTEGRATE")
    script(pg["INTEGRATE"], "Needs a human decision.\nSTATUS: NEED YOUR APPROVAL\nNEXT: VERIFY")
    w = env.worker(pg, auto=True)
    w.begin(0.5)
    w.step_guarded()
    idle(pg["ORCHESTRATOR"])
    w.step_guarded()
    idle(pg["INTEGRATE"])
    w.step_guarded()
    assert w.paused and w.paused.kind == "approval" and w.paused.role == "INTEGRATE"
    assert sub(pg["INTEGRATE"]) == ["N"] and sub(pg["VERIFY"]) == []


def t_stop_precedes_approval(env):
    pg, w = _auto_run(env, ["Please approve.\nSTATUS: NEED YOUR APPROVAL\nSTATUS: STOP\nNEXT: TEST"])
    assert w.paused and w.paused.kind == "stop"
    never_approved(pg)


def t_legacy_setting_does_not_block_routine_next(env):
    pg, w = _auto_run(env, ["No additional operator approval is required.\nNEXT: TEST"])
    assert w.paused is None
    assert sub(pg["TEST"]) == ["N"]
    never_approved(pg)


def t_legacy_approval_journal_never_retries(env):
    pg = env.rig()
    w = env.worker(pg, auto=True)
    p = relay.new_pending("ORCHESTRATOR", "ORCHESTRATOR", "old-reply")
    p.update(text=relay.APPROVE_TEXT, approval=True, auto=True, state="sending")
    w.state["stage"]["pending"] = p
    w.save()
    w2 = env.worker(pg, assign=False, auto=True)
    w2.begin(0.5)
    w2.step_guarded()
    assert w2.paused and w2.paused.kind == "stop"
    assert w2.state["stage"]["pending"] is None
    never_approved(pg)



def t_positive_delivery_receipt(env):
    pg = env.rig()
    page = pg["TEST"]
    page.set_content('<div data-user-message-bubble>N</div><div data-turn-key="old"></div>')
    pending = relay.new_pending("TEST", "FIX", "reply")
    pending["state"] = "sending"
    pending["dest_chat"] = page.url
    pending["dest_before"] = {"user_count": 1, "turn_key": "old",
                              "user_selector": "[data-user-message-bubble]"}
    assert not relay.landed(page, pending)
    page.evaluate("document.querySelector('[data-turn-key]').removeAttribute('data-turn-key')")
    assert not relay.landed(page, pending)
    page.evaluate("document.querySelectorAll('div')[1].setAttribute('data-turn-key', 'new')")
    assert not relay.landed(page, pending)
    page.evaluate("document.body.insertAdjacentHTML('beforeend', '<div data-user-message-bubble>N</div>')")
    assert relay.landed(page, pending)
    page.evaluate("document.querySelectorAll('[data-user-message-bubble]')[1].innerText = 'other'")
    assert not relay.landed(page, pending)
    page.evaluate("document.querySelectorAll('[data-user-message-bubble]')[1].innerText = 'N'")
    wrong = dict(pending, dest_chat=BASE + "/c/wrong")
    assert not relay.landed(page, wrong)
    assert not relay.landed(page, dict(pending, dest_before=None))
    assert not relay.landed(page, dict(pending, dest_before={"user_count": 0}))
    page.set_content('<div data-message-author-role="user">N</div><div data-message-author-role="user">N</div>')
    assert not relay.landed(page, pending), "selector switch is not evidence"
    page.set_content('<div data-user-message-bubble>N</div>')
    empty = dict(pending, dest_before={"user_count": 0, "user_selector": None})
    assert relay.landed(page, empty), "first genuine user message should be confirmable"


def t_queued_stale_n_never_finalizes(env):
    pg = env.rig()
    page = pg["TEST"]
    page.evaluate("mock.seed([{user:'N', assistant:'old reply'}])")
    w = env.worker(pg)
    w.state["run_enabled"] = True
    w.state["stage"]["active"] = "FIX"
    w.state["stage"]["pending"] = relay.new_pending("TEST", "FIX", "source-reply")
    w.save()
    original = w.type_and_send
    def crash_before_send(*args, **kwargs):
        raise Crash()
    w.type_and_send = crash_before_send
    try:
        w.deliver()
    except Crash:
        pass
    finally:
        w.type_and_send = original
    p = relay.load_state()["stage"]["pending"]
    assert p and p["state"] == "sending"
    assert p["dest_before"]["user_count"] == 1
    assert p["dest_chat"] == page.url
    assert not relay.landed(page, p), "old N is not a receipt"


TESTS = [t_positive_delivery_receipt, t_queued_stale_n_never_finalizes, t_parse_rules, t_streaming_reply, t_streaming_without_stop_button, t_stale_next_line,
         t_test_routes_back_to_fix, t_disagreement_to_orchestrator, t_next_none_pauses_then_resumes,
         t_approval_request_pauses, t_unsent_draft, t_restart_after_enter, t_restart_before_typing,
         t_restart_after_fill_before_enter, t_duplicates_and_second_copy, t_full_chat_then_replace,
         t_unrecognized_format, t_signed_out, t_send_button_fallback, t_wrong_window_is_never_used,
         t_approve_button, t_approve_refused_on_stop, t_approve_blocked_by_draft,
         t_approve_restart_after_enter,          t_auto_replace_from_pinned,
         t_full_reload_sees_renewed_pin,
         t_auto_replace_waits_for_agent_prompt, t_auto_replace_ambiguous,
         t_auto_replace_strict_titles_without_pinned_heading,
         t_window_refresh_adopts_new_chat, t_step_adopts_when_active_window_refreshed,
         t_legacy_auto_approve_never_sends, t_auto_approve_cannot_be_enabled, t_approval_pauses_other_roles,
         t_stop_precedes_approval, t_legacy_setting_does_not_block_routine_next, t_legacy_approval_journal_never_retries]

if __name__ == "__main__":
    failed = 0
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception:
            browser = p.chromium.launch(channel="msedge")
        env = Env(browser)
        for t in TESTS:
            try:
                t(env)
                print(f"PASS  {t.__name__}")
            except BaseException:
                failed += 1
                print(f"FAIL  {t.__name__}\n{traceback.format_exc()}")
            finally:
                env.close()
        browser.close()
    print(f"\n{len(TESTS) - failed} of {len(TESTS)} passed")
    sys.exit(1 if failed else 0)
