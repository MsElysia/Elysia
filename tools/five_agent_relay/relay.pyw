"""
Five-chat relay for the Elysia agents.

It reads the last finished reply of the active ChatGPT chat, and if that reply ends
with a valid "NEXT: <ROLE>" line it sends N to that role's chat. Approval text
requires operator confirmation. It never calls model or GitHub APIs itself.

It talks only to a local Edge started by open_relay_browser.bat (DevTools port 9222).
Edit the SETTINGS block if ChatGPT's page changes.

Rollback: if this build misbehaves, stop it and run relay_stable_working.pyw
(the last known-good copy) or start_relay_stable.bat.
"""
import hashlib
import json
import os
import queue
import re
import shutil
import threading
import time
import traceback
from datetime import datetime
from urllib.parse import urljoin

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
except ImportError:          # lets the logic be imported where Tk is missing
    tk = None
try:
    import winsound
except ImportError:
    winsound = None

# ======================= SETTINGS =======================
ROLES = ["FIX", "TEST", "INTEGRATE", "VERIFY", "ORCHESTRATOR"]   # numbered 1-5 in this order
NUDGE_TEXT = "N"                 # the message sent to the next chat
APPROVE_TEXT = "Approved"        # sent only by the operator-confirmed Approve button
AUTO_APPROVE_DEFAULT = False     # retained for legacy state compatibility; never auto-approve
START_ROLE = "ORCHESTRATOR"      # a fresh Start sends one N here
AUTO_REPLACE = True              # when a chat is full, follow a fresh pin or that role's refreshed window
AUTO_RENEW = True                # if no fresh pin, preserve old chat, create/prompt/pin new one
CDP_URL = "http://127.0.0.1:9222"
DEFAULT_INTERVAL_MIN = 20
FULL_RETRY_INTERVAL_MIN = 10     # how often to refresh/re-check pins while a chat is full
STABLE_GAP = 2.0                 # seconds between the two "reply is stable" reads
CONFIRM_FIRST = 6.0              # seconds to wait for Enter to take effect
CONFIRM_SECOND = 20.0            # extra seconds after trying the Send button
PAGE_URL_PATTERN = r"^https://(chatgpt\.com|chat\.openai\.com)/"
STATE_VERSION = 4
PROTECTED_ATTENTION = ("approval", "stop", "none", "format")
LOG_MAX_BYTES = 1_500_000        # rotate relay.log past this size
RELOAD_BACKOFF_SEC = 120         # after a pin-reload timeout, wait before reloading again
CDP_RETRY_BASE_SEC = 5           # first CDP reconnect wait; doubles up to 60s
MAX_RETIRED_PER_ROLE = 40
RENEW_REPLY_WAIT_SEC = 600       # wait for the pasted agent prompt to finish answering
NEW_CHAT_IN_PROJECT = "New chat in Elysia"  # aria-label; falls back to plain New chat
AGENT_PROMPT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_instructions")
AGENT_PROMPT_FILES = {
    "FIX": "1 FIX.txt",
    "TEST": "2 TEST.txt",
    "INTEGRATE": "3 INTEGRATE.txt",
    "VERIFY": "4 VERIFY.txt",
    "ORCHESTRATOR": "5 ORCHESTRATOR.txt",
}

# ChatGPT page elements (CSS). Each list is tried in order.
STOP_BUTTON = ('[data-testid="stop-button"], button[aria-label="Stop generating"], '
               'button[aria-label="Stop streaming"], button[aria-label*="stop" i]')
SEND_BUTTON = ('button[data-testid="send-button"], button[aria-label*="send" i], '
               'button[data-testid*="send" i]')
LOGIN_SELECTORS = ('[data-testid="login-button"], [data-testid="signup-button"], '
                   'a[href*="/auth/login"]')
INPUT_SELECTORS = ['#prompt-textarea', 'div.ProseMirror[contenteditable="true"]',
                   '[contenteditable="true"]']
ASSISTANT_SELECTORS = ['[data-final-response] [data-response-body]',
                       '[data-response-body]',
                       '[data-message-author-role="assistant"]',
                       '[data-turn="assistant"]']
USER_SELECTORS = ['[data-user-message-bubble]',
                  '[data-message-author-role="user"]', '[data-turn="user"]']

LENGTH_LIMIT_PHRASES = [
    "maximum length for this conversation", "conversation is too long",
    "reached the maximum length", "conversation limit", "limit for this conversation",
]
# Replies that ask for the operator pause the relay even if they also name a role.
APPROVAL_PHRASES = [r"\boperator approval\b", r"\byour approval\b", r"\bplease approve\b"]
# ===================== END SETTINGS =====================

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "relay_state.json")
LOG_FILE = os.path.join(BASE, "relay.log")
LOCK_FILE = os.path.join(BASE, "relay.lock")
# Prefer the SETTINGS path; keep BASE-relative fallback if the constant was edited oddly.
if not os.path.isdir(AGENT_PROMPT_DIR):
    AGENT_PROMPT_DIR = os.path.join(BASE, "agent_instructions")

NEXT_RE = re.compile(r"^NEXT: (?:([1-5]) )?(FIX|TEST|INTEGRATE|VERIFY|ORCHESTRATOR|NONE)$")
STATUS_RE = re.compile(r"^STATUS: (NEED YOUR APPROVAL|STOP)\b")


def role_label(role):
    return f"{ROLES.index(role) + 1} {role}"


JS_PAGE_TEXT = """() => {
  const root = document.querySelector('main') || document.body;
  const skip = '[data-message-author-role], [data-turn], [data-rail-chat-transcript]';
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const out = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    const p = n.parentElement;
    if (!p || p.closest(skip)) continue;
    if (p.checkVisibility && !p.checkVisibility()) continue;
    out.push(n.textContent);
  }
  return out.join(' ');
}"""
JS_SIDEBAR_LINKS = r"""() => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();
  let scope = null, pinned = false;
  const heads = [...document.querySelectorAll('*')].filter(
    e => e.children.length === 0 && norm(e.textContent).toLowerCase() === 'pinned');
  for (const h of heads) {
    let el = h;
    for (let i = 0; i < 5 && el.parentElement; i++) {
      el = el.parentElement;
      if (el.querySelector('a[href*="/c/"]')) { scope = el; pinned = true; break; }
    }
    if (scope) break;
  }
  if (!scope) scope = document.querySelector('nav') || document.body;
  const links = [...scope.querySelectorAll('a[href*="/c/"]')].slice(0, 80).map(a => ({
    href: a.getAttribute('href') || '',
    text: norm(a.innerText) || norm(a.getAttribute('aria-label')) || norm(a.getAttribute('title'))}));
  return {pinned: pinned, links: links};
}"""
JS_WINDOW_BRIEF = r"""() => {
  const bodies = [...document.querySelectorAll('[data-response-body]')];
  const last = bodies.length ? bodies[bodies.length - 1] : null;
  const text = last ? (last.innerText || '') : '';
  const lines = text.split('\n').map(s => s.trim()).filter(Boolean);
  return {
    title: document.title || '',
    href: location.href.split('?')[0].split('#')[0],
    replies: bodies.length,
    lastLine: lines.length ? lines[lines.length - 1].slice(0, 160) : '',
    replyId: last ? (last.getAttribute('data-response-body') || '') : ''
  };
}"""

JS_MSG_ID = """e => {
  const v = e.getAttribute('data-response-body');
  if (v) return v;
  const m = e.matches('[data-message-id]') ? e : e.querySelector('[data-message-id]');
  return m ? m.getAttribute('data-message-id') : '';
}"""
# DOM reads without Playwright actionability waits (those can hang 30s on a detaching bubble).
JS_LAST_USER = """() => {
  const sels = ['[data-user-message-bubble]', '[data-message-author-role="user"]', '[data-turn="user"]'];
  for (const sel of sels) {
    const nodes = [...document.querySelectorAll(sel)];
    if (!nodes.length) continue;
    const el = nodes[nodes.length - 1];
    return {count: nodes.length, text: (el.innerText || '').trim(), selector: sel};
  }
  return {count: 0, text: null, selector: null};
}"""
JS_LAST_ASSISTANT = """() => {
  const sels = ['[data-final-response] [data-response-body]', '[data-response-body]',
                '[data-message-author-role="assistant"]', '[data-turn="assistant"]'];
  for (const sel of sels) {
    const nodes = [...document.querySelectorAll(sel)];
    if (!nodes.length) continue;
    const el = nodes[nodes.length - 1];
    let mid = el.getAttribute('data-response-body') || '';
    if (!mid) {
      const m = el.matches('[data-message-id]') ? el : el.querySelector('[data-message-id]');
      mid = m ? (m.getAttribute('data-message-id') || '') : '';
    }
    return {n: nodes.length, id: mid, text: el.innerText || ''};
  }
  return {n: 0, id: '', text: ''};
}"""
JS_TURN_META = """() => {
  const turns = [...document.querySelectorAll('[data-talvt-turn-state]')];
  const keys = [...document.querySelectorAll('[data-turn-key]')];
  const last = turns.length ? turns[turns.length - 1] : null;
  const lastKey = keys.length ? keys[keys.length - 1] : null;
  return {
    state: last ? last.getAttribute('data-talvt-turn-state') : null,
    turnKey: lastKey ? lastKey.getAttribute('data-turn-key') : null
  };
}"""
# Page outline for troubleshooting: tags, attribute names and text LENGTHS only.
JS_TREE = r"""(arg) => {
  let root;
  if (arg.sel === '@composer') {
    root = document.querySelector('[contenteditable]');
    for (let i = 0; root && i < 5 && root.parentElement; i++) root = root.parentElement;
  } else if (arg.sel === '@pinned') {
    const heads = [...document.querySelectorAll('*')].filter(
      e => e.children.length === 0 && (e.textContent || '').trim().toLowerCase() === 'pinned');
    root = heads[0] || null;
    for (let i = 0; root && i < 5 && root.parentElement; i++) {
      root = root.parentElement;
      if (root.querySelector('a[href*="/c/"]')) break;
    }
  } else { root = document.querySelector(arg.sel); }
  if (!root) return '';
  const out = [];
  const walk = (el, depth) => {
    if (out.length > arg.cap || depth > arg.depth) return;
    const len = (el.innerText || '').length;
    const keep = ['BUTTON', 'TEXTAREA', 'INPUT'].includes(el.tagName) || el.isContentEditable;
    if (len === 0 && depth > 0 && !keep) return;
    const attrs = [...el.attributes].filter(a => a.name.startsWith('data-') ||
        ['role', 'id', 'aria-label', 'contenteditable'].includes(a.name))
      .map(a => a.name + '=' + a.value.slice(0, 40)).join(' ');
    let extra = '';
    if (arg.links && el.tagName === 'A') {
      extra = ' href=...' + (el.getAttribute('href') || '').slice(-12) +
              ' title=' + JSON.stringify((el.innerText || '').trim().slice(0, 40));
    }
    out.push('  '.repeat(depth) + el.tagName.toLowerCase() + (attrs ? ' [' + attrs + ']' : '') +
             ' len=' + len + extra);
    for (const c of el.children) walk(c, depth + 1);
  };
  walk(root, 0);
  return out.join('\n');
}"""


# ---------------------------------------------------------------- small helpers
def rotate_log_if_needed():
    try:
        if os.path.isfile(LOG_FILE) and os.path.getsize(LOG_FILE) >= LOG_MAX_BYTES:
            bak = LOG_FILE + ".1"
            if os.path.isfile(bak):
                os.remove(bak)
            os.replace(LOG_FILE, bak)
    except OSError:
        pass


def log(msg):
    try:
        rotate_log_if_needed()
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
    except OSError:
        pass


def conv_id(url):
    m = re.search(r"/c/([0-9A-Za-z-]+)", url or "")
    return m.group(1) if m else None


def handled_key(url, reply_id):
    """Stable id for a finished reply (conversation id preferred over full URL)."""
    cid = conv_id(url) or strip_url(url) or ""
    return f"{cid}|{reply_id}"


def normalize_handled(entries):
    out, seen = [], set()
    for h in entries or []:
        s = str(h)
        if "|" not in s:
            continue
        left, rid = s.rsplit("|", 1)
        key = handled_key(left, rid)
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out[-200:]


def prune_retired(retired):
    cleaned = {}
    for role, ids in (retired or {}).items():
        uniq, seen = [], set()
        for c in ids or []:
            if not c or c in seen:
                continue
            seen.add(c)
            uniq.append(c)
        cleaned[role] = uniq[-MAX_RETIRED_PER_ROLE:]
    return cleaned


def name_matches_role(text, role, strict=False):
    """True when a window title or pinned-chat name belongs to this role."""
    if not text or not role:
        return False
    if strict:
        return re.fullmatch(r"\W*\d?\W*" + re.escape(role) + r"\W*", text, re.I) is not None
    return re.search(r"\b" + re.escape(role) + r"\b", text, re.I) is not None


def strip_url(url):
    return (url or "").split("#")[0].split("?")[0]


def same_chat(url_a, url_b):
    """True when both URLs are the same conversation (project path may differ)."""
    ca, cb = conv_id(url_a), conv_id(url_b)
    if ca and cb:
        return ca == cb
    return strip_url(url_a) == strip_url(url_b)


def is_chatgpt(url):
    return re.match(PAGE_URL_PATTERN, url or "") is not None


def new_pending(target, source_role, source_reply_id):
    return {"target": target, "source_role": source_role, "source_reply_id": source_reply_id,
            "text": NUDGE_TEXT, "state": "queued", "dest_before": None}


def default_state():
    return {"version": STATE_VERSION, "urls": {}, "retired": {},
            "interval": DEFAULT_INTERVAL_MIN, "last_handoff": "None yet",
            "auto_approve": AUTO_APPROVE_DEFAULT, "attention": None, "run_enabled": False,
            "stage": {"active": None, "baseline": None, "source_role": None,
                      "source_reply_id": None, "pending": None, "handled": [],
                      "auto_approvals": 0}}


def normalize_attention_identity(state):
    """Capture original protected attention identity; never replace an existing capture."""
    att = state.get("attention")
    if not isinstance(att, dict) or att.get("kind") not in PROTECTED_ATTENTION:
        return
    role = att.get("role")
    stage = state.get("stage") or {}
    saved = (state.get("urls") or {}).get(role) or ""
    # Legacy state can only recover the identity still present in its journal.
    att.setdefault("chat", saved if role in ROLES and conv_id(saved) else "")
    att.setdefault("reply_id", stage.get("baseline") if stage.get("active") == role else None)


def load_state():
    s = default_state()
    if not os.path.isfile(STATE_FILE):
        return s
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise ValueError("state root is not an object")
        s.update({k: v for k, v in loaded.items() if k != "stage"})
        stage = loaded.get("stage") or {}
        if isinstance(stage, dict):
            s["stage"].update(stage)
        s["stage"]["handled"] = normalize_handled(s["stage"].get("handled"))
        s["retired"] = prune_retired(s.get("retired"))
        s["version"] = STATE_VERSION
        s["auto_approve"] = False  # never restore legacy blanket approval authority
        # Old states cannot distinguish a deliberate Pause from a crash. Require Start once.
        s["run_enabled"] = loaded.get("run_enabled") is True
        if s.get("attention") is not None and not isinstance(s.get("attention"), dict):
            s["attention"] = None
        normalize_attention_identity(s)
    except Exception as e:
        try:
            bak = STATE_FILE + ".corrupt.bak"
            shutil.copy2(STATE_FILE, bak)
            log(f"state load failed ({type(e).__name__}: {e}); kept backup at {bak}")
        except Exception:
            log(f"state load failed ({type(e).__name__}: {e}); using defaults")
        s["run_enabled"] = False  # any load failure must not enable sends
    return s


def save_state(state):
    """Write to a temp file, flush to disk, then swap it in (never a half-written file)."""
    state = dict(state)
    state["version"] = STATE_VERSION
    state["auto_approve"] = False
    state["run_enabled"] = state.get("run_enabled") is True
    st = dict(state.get("stage") or {})
    st["handled"] = normalize_handled(st.get("handled"))
    state["stage"] = st
    state["retired"] = prune_retired(state.get("retired"))
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


_lock_handle = None


def acquire_single_instance():
    """True if this is the only copy running."""
    global _lock_handle
    if os.name == "nt":
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        _lock_handle = kernel.CreateMutexW(None, False, "Local\\FiveChatRelayMutex")
        return ctypes.get_last_error() != 183        # 183 = ERROR_ALREADY_EXISTS
    import fcntl
    handle = open(LOCK_FILE, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _lock_handle = handle
    return True


def beep(times=3):
    if winsound is None:
        return
    for _ in range(times):
        winsound.Beep(1000, 250)
        time.sleep(0.1)


# ---------------------------------------------------------------- reading a reply
def clean_line(line):
    return line.strip().strip("*_`~ \t").strip()


def soft_approval_request(text):
    """True when the reply asks for approval, not when it says approval is unnecessary."""
    for ph in APPROVAL_PHRASES:
        for m in re.finditer(ph, text, re.I):
            start = max(0, m.start() - 70)
            end = min(len(text), m.end() + 70)
            window = text[start:end]
            if re.search(r"\b(no|not|without|already)\b[\s\S]{0,50}" + ph, window, re.I):
                continue
            if re.search(ph + r"[\s\S]{0,40}\b(not required|already granted|unnecessary|not needed)\b",
                         window, re.I):
                continue
            return True
    return False


def classify(text):
    """What the newest finished reply asks for. Only the LAST nonblank line can hand off."""
    cleaned = [clean_line(l) for l in text.splitlines() if l.strip()]
    stop = None
    approval = None
    for c in cleaned:
        m = STATUS_RE.match(c)
        if m and m.group(1) == "NEED YOUR APPROVAL":
            approval = c
        elif m:
            stop = c
    if stop:
        return {"kind": "stop", "detail": stop}
    if approval:
        return {"kind": "approval", "detail": approval}
    if soft_approval_request(text):
        return {"kind": "approval", "detail": "it asks for operator approval"}
    if not cleaned:
        return {"kind": "unrecognized", "detail": "(empty reply)", "last": ""}
    last = cleaned[-1]
    m = NEXT_RE.match(last)
    if m:
        num, name = m.groups()
        if name == "NONE":
            if not num:
                return {"kind": "none"}
        elif not num or int(num) == ROLES.index(name) + 1:
            return {"kind": "next", "role": name}
    return {"kind": "unrecognized", "last": last}


def explain(text):
    """The few lines before the NEXT line, for the operator to read."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    body = lines[:-1] if lines and NEXT_RE.match(clean_line(lines[-1])) else lines
    snippet = " / ".join(body[-3:])
    return snippet[:300]


# ---------------------------------------------------------------- page reading
def find_all(page, selectors):
    for fr in page.frames:
        for sel in selectors:
            loc = fr.locator(sel)
            if loc.count() > 0:
                return loc
    return None


def last_attr(page, selector, attr):
    for fr in page.frames:
        loc = fr.locator(selector)
        n = loc.count()
        if n > 0:
            return loc.nth(n - 1).get_attribute(attr)
    return None


def count_user(page):
    try:
        return int(page.evaluate(JS_LAST_USER).get("count") or 0)
    except Exception:
        loc = find_all(page, USER_SELECTORS)
        try:
            return loc.count() if loc else 0
        except Exception:
            return 0


def last_user_text(page):
    try:
        return page.evaluate(JS_LAST_USER).get("text")
    except Exception:
        return None


def stop_visible(page):
    try:
        return any(fr.locator(STOP_BUTTON).first.is_visible() for fr in page.frames)
    except Exception:
        return False


def last_turn_state(page):
    try:
        return page.evaluate(JS_TURN_META).get("state")
    except Exception:
        return last_attr(page, "[data-talvt-turn-state]", "data-talvt-turn-state")


def last_message(page):
    try:
        info = page.evaluate(JS_LAST_ASSISTANT)
    except Exception:
        return None, ""
    n = int(info.get("n") or 0)
    if n <= 0:
        return None, ""
    text = info.get("text") or ""
    mid = info.get("id") or ""
    if not mid:
        mid = f"n{n}-" + hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:12]
    # A stuck in_progress turn can keep an old body id; fingerprint the text so a finished
    # reply is still treated as new once the text stops changing.
    state = last_turn_state(page)
    if state and state != "complete":
        mid = f"p-{hashlib.sha1((mid + '|' + text).encode('utf-8', 'ignore')).hexdigest()[:16]}"
    return mid, text


def is_generating(page):
    if stop_visible(page):
        return True
    state = last_turn_state(page)
    return state is not None and state != "complete"


def composer(page):
    """Return a visible, editable chat box. ChatGPT often keeps a hidden ProseMirror around."""
    for fr in page.frames:
        for sel in INPUT_SELECTORS:
            loc = fr.locator(sel)
            n = loc.count()
            for i in range(n):
                box = loc.nth(i)
                try:
                    if box.is_editable() and box.is_visible():
                        return box
                except Exception:
                    continue
    return None


def composer_text(box):
    try:
        return (box.inner_text(timeout=2000) or "").strip()
    except Exception:
        try:
            return (box.evaluate("e => (e.innerText || '').trim()") or "").strip()
        except Exception:
            return ""


def page_text(page):
    try:
        return " ".join(fr.evaluate(JS_PAGE_TEXT) for fr in page.frames).lower()
    except Exception:
        return ""


def snapshot(page):
    s = {}
    try:
        s["loading"] = page.evaluate("document.readyState") != "complete"
    except Exception:
        s["loading"] = True
    try:
        s["signed_out"] = any(fr.locator(LOGIN_SELECTORS).first.is_visible() for fr in page.frames)
    except Exception:
        s["signed_out"] = False
    s["generating"] = is_generating(page)
    box = composer(page)
    s["composer"] = box is not None
    s["draft"] = composer_text(box) if box is not None else ""
    text = page_text(page)
    s["full"] = any(ph in text for ph in LENGTH_LIMIT_PHRASES)
    s["id"], s["text"] = last_message(page)
    return s


def user_receipt(page):
    """Read count and newest text together; failure is not an empty conversation."""
    try:
        info = page.evaluate(JS_LAST_USER)
        count = info["count"]
        selector = info["selector"]
        text = info["text"]
        if type(count) is not int or count < 0:
            return None
        if count == 0:
            if selector is not None or text is not None:
                return None
        elif selector not in USER_SELECTORS or not isinstance(text, str):
            return None
        return info
    except Exception:
        return None


def comparable_receipt(before, current):
    if not isinstance(before, dict) or not current:
        return False
    count = before.get("user_count")
    if type(count) is not int or count < 0:
        return False
    # Older journals had no selector and could report zero on a failed DOM read.
    # Positive legacy counts are usable; ambiguous legacy zero requires review.
    if "user_selector" not in before:
        return count > 0
    selector = before["user_selector"]
    return (count == 0 and selector is None) or (
        count > 0 and selector in USER_SELECTORS and current["selector"] == selector)


def landed(page, pending):
    """Confirm only positive new-user evidence in the original destination."""
    before = pending.get("dest_before")
    dest = pending.get("dest_chat")
    if not dest or not conv_id(dest) or not same_chat(page.url, dest):
        return False
    current = user_receipt(page)
    if not comparable_receipt(before, current):
        return False
    return current["text"] == pending["text"] and current["count"] > before["user_count"]


def load_agent_prompt(role):
    """Read the on-disk agent prompt for this role (agent_instructions/)."""
    name = AGENT_PROMPT_FILES.get(role)
    if not name:
        return None
    path = os.path.join(AGENT_PROMPT_DIR, name)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
        return text or None
    except OSError as e:
        log(f"prompt load failed for {role}: {e}")
        return None


def full_resume(role):
    if AUTO_RENEW:
        return (f"The relay will preserve the full '{role}' chat, open a new one in Elysia, "
                f"paste agent_instructions\\{AGENT_PROMPT_FILES.get(role, '?')}, rename it to "
                f"'{role_label(role)}', pin it, and continue. If that fails, pin a fresh chat "
                f"named '{role}' yourself.")
    if AUTO_REPLACE:
        return (f"Pin a fresh chat named '{role}' (agent prompt pasted and answered). About every "
                f"{FULL_RETRY_INTERVAL_MIN:g} min the relay refreshes the '{role}' window and "
                "re-reads the pinned list, or adopts that window if you already navigated it onto "
                "the new chat.")
    return ("Paste its agent prompt into a fresh chat, pick that chat in its dropdown, then press "
            "Replace Chat.")


class Attention(Exception):
    """Something the operator has to look at. The relay stops and says exactly what."""

    def __init__(self, kind, reason, resume="", role=None):
        super().__init__(reason)
        self.kind, self.reason, self.resume, self.role = kind, reason, resume, role


# ---------------------------------------------------------------- the worker
class Worker(threading.Thread):
    """Owns the browser connection and the relay state. All page work happens here."""

    def __init__(self, ui_queue):
        super().__init__(daemon=True)
        self.ui = ui_queue
        self.cmds = queue.Queue()
        self.state = load_state()
        self.browser = None
        self.tabs = {}           # label -> page
        self.pages = {}          # role -> page
        self.staged = {}         # role -> label chosen but not yet confirmed with Replace Chat
        self.running = False
        self.paused = None       # Attention while the relay needs the operator
        self.next_check = 0.0
        self.next_beep = 0.0
        self.interval = float(self.state["interval"]) * 60
        self.full_retry_at = 0.0
        self.sidebar_note = ""
        self.diag_logged = set()          # roles that already got a heavy DOM dump this run
        self._reload_fail_at = {}         # role -> unix time of last pin-reload failure
        self._cdp_fail_streak = 0
        self._cdp_retry_at = 0.0
        self._restore_attention_from_state()

    # ---- UI helpers
    def status(self, text, level="info"):
        self.ui.put(("status", text, level))
        self.push_ops()

    def waiting(self, text):
        if self.paused and self.paused.kind == "full" and AUTO_REPLACE:
            t = time.strftime("%H:%M", time.localtime(
                self.full_retry_at or (time.time() + FULL_RETRY_INTERVAL_MIN * 60)))
            self.status(f"{text} Next pin check about {t}.")
        else:
            t = time.strftime("%H:%M", time.localtime(time.time() + self.interval))
            self.status(f"{text} Next check about {t}.")

    def push_tabs(self):
        assigned = {}
        for role, page in self.pages.items():
            for label, p in self.tabs.items():
                if p is page:
                    assigned[role] = label
        self.ui.put(("tabs", list(self.tabs.keys()), assigned))

    def push_stage(self):
        st = self.state["stage"]
        self.ui.put(("active", role_label(st["active"]) if st["active"] else "(not started)"))
        self.ui.put(("handoff", self.state["last_handoff"]))
        self.push_ops()

    def push_ops(self):
        st = self.state["stage"]
        parts = []
        p = st.get("pending")
        if p:
            parts.append(f"Pending {p.get('text', NUDGE_TEXT)}→{p.get('target')} ({p.get('state')})")
        else:
            parts.append("Pending: none")
        if self.running and not self.paused and self.next_check:
            parts.append("Next check ~" + time.strftime("%H:%M", time.localtime(self.next_check)))
        elif self.running and self.paused and self.paused.kind == "full" and AUTO_REPLACE:
            when = self.full_retry_at or (time.time() + FULL_RETRY_INTERVAL_MIN * 60)
            parts.append("Pin check ~" + time.strftime("%H:%M", time.localtime(when)))
        cdp = "CDP ok" if (self.browser and self.browser.is_connected()) else "CDP down"
        parts.append(cdp)
        self.ui.put(("ops", " | ".join(parts)))

    def _restore_attention_from_state(self):
        att = self.state.get("attention")
        if not isinstance(att, dict) or not att.get("kind"):
            return
        self.paused = Attention(att.get("kind"), att.get("reason") or "Needs attention",
                                att.get("resume") or "", att.get("role"))
        if self.paused.kind == "full" and AUTO_REPLACE:
            self.full_retry_at = 0.0

    def _clear_attention_state(self):
        if self.state.get("attention") is not None:
            self.state["attention"] = None
            self.save()

    def save(self):
        save_state(self.state)

    # ---- main loop
    def run(self):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                self.pw = pw
                self.ui.put(("interval", self.state["interval"]))
                self.ui.put(("auto", self.state["auto_approve"]))
                self.push_stage()
                if self.paused is not None:
                    a = self.paused
                    self.ui.put(("attention", f"{a.reason}\n{a.resume}".strip(), a.kind, a.role))
                    self.ui.put(("running", False))
                    self.status("Restored previous attention after restart.", "warn")
                self.refresh_tabs()
                # Resume after restart when a handoff is mid-flight, a role is active, or a
                # full-chat pin/auto-renew watch should keep running.
                st0 = self.state.get("stage") or {}
                pend = st0.get("pending")
                full_watch = (self.paused is not None and self.paused.kind == "full"
                              and AUTO_REPLACE)
                if self.state.get("run_enabled") is not True:
                    self.ui.put(("running", False))
                    self.status("Paused. Press Start to continue.")
                elif full_watch or (self.paused is None and (
                        (pend and pend.get("target")
                         and pend.get("state") in ("queued", "sending", "unconfirmed"))
                        or st0.get("active"))):
                    self.running = True
                    self.next_check = 0.0
                    if full_watch:
                        self.full_retry_at = 0.0
                        self.ui.put(("running", False))  # still needs attention, but worker runs
                        self.status(f"Resuming full-chat recovery for "
                                    f"{role_label(self.paused.role)} after restart.")
                        log(f"auto-resume full {self.paused.role}")
                    else:
                        self.ui.put(("running", True))
                        if pend and pend.get("target"):
                            self.status(f"Resuming pending {pend.get('text', NUDGE_TEXT)}→"
                                        f"{pend.get('target')} after restart.")
                            log(f"auto-resume pending {pend.get('source_role')} -> "
                                f"{pend.get('target')} state={pend.get('state')}")
                        else:
                            self.status(f"Resuming watch on {role_label(st0['active'])} "
                                        "after restart.")
                            log(f"auto-resume active {st0['active']}")
                while True:
                    try:
                        cmd = self.cmds.get(timeout=1)
                    except queue.Empty:
                        cmd = None
                    if cmd is not None:
                        if cmd[0] == "quit":
                            break
                        self.handle(cmd)
                    self.tick()
        except Exception as e:
            log(traceback.format_exc())
            self.status(f"Internal error: {e}", "error")

    def handle(self, cmd):
        try:
            name = cmd[0]
            if name == "refresh":
                self.refresh_tabs()
            elif name == "choose":
                self.choose(cmd[1], cmd[2])
            elif name == "replace":
                self.replace()
            elif name == "show":
                self.show(cmd[1])
            elif name == "start":
                self.begin(cmd[1])
            elif name == "pause":
                self.pause_by_user()
            elif name == "check":
                self.check_now(cmd[1])
            elif name == "delivery":
                self.resolve_delivery(cmd[1])
            elif name == "approve":
                self.approve()
            elif name == "auto":
                # Older UI/state callers must not enable blanket approval.
                self.state["auto_approve"] = False
                self.save()
                self.ui.put(("auto", False))
                self.status("Approval requests require operator confirmation.")
        except Attention as a:
            self.pause(a)
        except Exception as e:
            log(traceback.format_exc())
            self.status(f"Error: {e}", "error")

    def tick(self):
        now = time.time()
        try:
            # Quiet reconnect attempts while waiting / idle so a dropped CDP recovers.
            if (not (self.browser and self.browser.is_connected())
                    and now >= self._cdp_retry_at):
                self.ensure_browser(quiet=True)
            if self.state.get("run_enabled") is True and self.running and not self.paused and now >= self.next_check:
                self.step_guarded()
                self.next_check = time.time() + self.interval
            waiting_for_fresh = (self.paused is not None and self.paused.kind == "full"
                                 and AUTO_REPLACE)
            if self.state.get("run_enabled") is True and self.running and waiting_for_fresh and now >= self.full_retry_at:
                self.retry_full()
            elif self.paused and not waiting_for_fresh and now >= self.next_beep:
                beep()
                self.next_beep = time.time() + 30
            self.push_ops()
        except Attention as a:
            self.pause(a)
        except Exception as e:
            log(traceback.format_exc())
            self.status(f"Error during check: {e}", "error")

    # ---- window assignment
    def ensure_browser(self, quiet=False):
        """Connect (or reconnect) to the relay Edge over CDP. Uses capped backoff."""
        if self.browser and self.browser.is_connected():
            self._cdp_fail_streak = 0
            return True
        now = time.time()
        if now < self._cdp_retry_at:
            return False
        try:
            self.browser = self.pw.chromium.connect_over_cdp(CDP_URL)
            self._cdp_fail_streak = 0
            self._cdp_retry_at = 0.0
            log("CDP connected")
            return True
        except Exception as e:
            self.browser = None
            self._cdp_fail_streak += 1
            delay = min(60, CDP_RETRY_BASE_SEC * (2 ** min(self._cdp_fail_streak - 1, 3)))
            self._cdp_retry_at = now + delay
            log(f"CDP reconnect failed ({type(e).__name__}: {e}); retry in {delay:.0f}s")
            if not quiet:
                self.status("Cannot reach the relay browser. Start it with the 'Relay Browser' "
                            "shortcut, then click Refresh windows.", "warn")
            return False

    def chatgpt_pages(self):
        out = []
        if not (self.browser and self.browser.is_connected()):
            return out
        for ctx in self.browser.contexts:
            for p in ctx.pages:
                if not p.is_closed() and is_chatgpt(p.url):
                    out.append(p)
        return out

    def refresh_tabs(self):
        if not self.ensure_browser():
            self.tabs, self.pages = {}, {}
            self.push_tabs()
            return
        labels, n = {}, 0
        for p in self.chatgpt_pages():
            n += 1
            try:
                title = (p.title() or "ChatGPT")[:36]
            except Exception:
                title = "ChatGPT"
            labels[f"{n}: {title}  [...{strip_url(p.url)[-10:]}]"] = p
        self.tabs = labels
        pages = {}
        used = set()
        for role in ROLES:                      # match by conversation id (path prefix may change)
            saved = self.state["urls"].get(role)
            locked = self.locked_chat(role)
            if locked is not None and (not saved or not same_chat(saved, locked)):
                continue
            for label, p in labels.items():
                if label in used:
                    continue
                if saved and same_chat(p.url, saved) and not self.identity_conflict(role, p.url, pages):
                    pages[role] = p
                    used.add(label)
                    # keep saved URL in sync if ChatGPT dropped the project prefix
                    if strip_url(p.url) != saved:
                        self.state["urls"][role] = strip_url(p.url)
                        self.save()
                    break
        for role in ROLES:                      # still missing: exact role window title
            if role in pages or self.locked_chat(role) is not None:
                continue
            for label, p in labels.items():
                if label in used:
                    continue
                try:
                    title = p.title() or ""
                except Exception:
                    title = ""
                if (name_matches_role(title, role, strict=True) and conv_id(p.url)
                        and not self.identity_conflict(role, p.url, pages)):
                    pages[role] = p
                    used.add(label)
                    break
        self.pages = pages
        self.push_tabs()
        self.status(f"Found {len(labels)} ChatGPT window(s); {len(pages)} of 5 roles assigned.")

    def locked_chat(self, role):
        """None means replaceable; empty means a locked but unidentified chat."""
        att = self.state.get("attention") or {}
        if att.get("kind") in PROTECTED_ATTENTION and att.get("role") == role:
            return att.get("chat") or ""
        p = (self.state.get("stage") or {}).get("pending") or {}
        saved = self.state["urls"].get(role) or ""
        if p.get("target") == role and (p.get("state") in ("sending", "unconfirmed")
                                        or p.get("approval") or p.get("own_draft_ok")):
            return p.get("dest_chat") or saved
        if p.get("source_role") == role and p.get("source_reply_id") and p.get("target") != role:
            return p.get("source_chat") or saved
        return None

    def identity_conflict(self, role, url, pages=None):
        """A role cannot share a conversation with any other saved or live role."""
        cid = conv_id(url)
        if not cid:
            return None
        for other, saved in self.state["urls"].items():
            if other != role and conv_id(saved) == cid:
                return other
        for other, page in (self.pages if pages is None else pages).items():
            if other != role and not page.is_closed() and conv_id(page.url) == cid:
                return other
        return None

    def require_binding(self, role, url, pages=None):
        locked = self.locked_chat(role)
        if locked is not None and (not conv_id(locked) or not same_chat(locked, url)):
            p = self.state["stage"].get("pending") or {}
            kind = "delivery" if p.get("target") == role and p.get("state") in ("sending", "unconfirmed") else "window"
            raise Attention(kind, f"{role_label(role)} must keep its original conversation.",
                            "Reopen the original chat; resolve the outstanding attention or delivery.", role)
        other = self.identity_conflict(role, url, pages)
        if other:
            raise Attention("setup", f"Conversation already belongs to {role_label(other)}.",
                            "Assign a different conversation to each role.", role)

    def protected_identity(self, role):
        att = self.state.get("attention") or {}
        st = self.state["stage"]
        chat, rid = att.get("chat"), att.get("reply_id")
        if (att.get("kind") not in PROTECTED_ATTENTION or att.get("role") != role
                or not chat or not conv_id(chat) or not rid
                or st["active"] != role or st["baseline"] != rid
                or not same_chat(chat, self.state["urls"].get(role))
                or self.identity_conflict(role, chat)):
            return None, None
        return chat, rid

    def bind(self, role, page):
        url = strip_url(page.url)
        self.require_binding(role, url)
        if not is_chatgpt(url) or not conv_id(url):
            raise Attention("setup", f"That window is not a saved conversation yet (no /c/ in its "
                                     f"address). Send one message in it first, then pick it for {role}.")
        for other, p in self.pages.items():
            if p is page and other != role:
                raise Attention("setup", f"That chat is already assigned to {other}.")
        old = self.state["urls"].get(role)
        changed = bool(old and not same_chat(old, url))
        if changed and self.locked_chat(role) is not None:
            raise Attention("delivery", "Saved binding conflicts with the handoff identity.",
                            "Inspect the original journal before changing the role chat.", role)
        if changed:
            p = self.state["stage"].get("pending")
            if p and p.get("source_role") == role and p.get("source_reply_id"):
                p.setdefault("source_chat", old)
            cid = conv_id(old)
            if cid:
                retired = self.state["retired"].setdefault(role, [])
                if cid not in retired:
                    retired.append(cid)
        self.pages[role] = page
        self.state["urls"][role] = url
        if changed:
            # Commit URL, retired identity, carried handoff and attention together.
            self.after_bind(role, page)
        else:
            self.save()

    def cancelled_full_for(self, role):
        """Only a never-attempted explicit approval canceled on a full chat qualifies."""
        att = self.state.get("attention") or {}
        record = att.get("cancelled_approval")
        chat, rid = self.protected_identity(role)
        if (not self.paused or self.paused.kind != "stop" or att.get("kind") != "stop"
                or not isinstance(record, dict) or not chat or not rid
                or self.state["stage"].get("pending") is not None):
            return None
        if (record.get("outcome") != "cancelled_before_send_full"
                or record.get("role") != role or record.get("reply_id") != rid
                or not same_chat(record.get("chat"), chat)):
            return None
        return record

    def choose(self, role, label):
        page = self.tabs.get(label)
        if page is None:
            return
        cancelled = self.cancelled_full_for(role)
        if cancelled and not same_chat(page.url, cancelled["chat"]):
            # This only stages a selection. No bind or transfer of approval occurs.
            if (not is_chatgpt(page.url) or not conv_id(page.url)
                    or self.identity_conflict(role, page.url)):
                self.status("Choose a separate saved conversation for the replacement.", "warn")
                return
            self.staged[role] = label
            self.status("Press Replace Chat to recover from the cancelled approval; no approval will be sent.", "warn")
            return
        try:
            self.require_binding(role, page.url)
        except Attention as a:
            self.status(a.reason, "warn")
            self.push_tabs()
            return
        if role in self.pages:
            if self.pages[role] is page:
                self.staged.pop(role, None)
                return
            self.staged[role] = label
            self.status(f"{role_label(role)}: press Replace Chat to switch it to the chat you picked.",
                        "warn")
            return
        try:
            self.bind(role, page)
            self.status(f"{role_label(role)} assigned.")
        except Attention as a:
            self.status(a.reason, "warn")
            self.push_tabs()

    def show(self, role):
        page = self.pages.get(role)
        if page is None or page.is_closed():
            raise Attention("setup", f"{role} has no usable window assigned.")
        page.bring_to_front()

    def replace(self):
        if len(self.staged) != 1:
            self.status("Pick the replacement chat in that role's dropdown first (one role at a time).",
                        "warn")
            return
        role, label = next(iter(self.staged.items()))
        page = self.tabs.get(label)
        if page is None:
            self.staged.clear()
            self.status("That window is gone. Refresh windows and pick again.", "warn")
            return
        if self.cancelled_full_for(role):
            self.replace_cancelled_approval(role, page)
            return
        if self.state.get("run_enabled") is not True:
            self.status("Press Start before replacing an active chat.", "warn")
            return
        if self.paused and self.paused.kind in ("approval", "stop", "none", "format", "delivery"):
            self.status("Resolve the current attention before replacing a chat.", "warn")
            return
        pending = self.state["stage"].get("pending")
        if pending and pending.get("target") == role and pending.get("state") in ("sending", "unconfirmed"):
            self.status("Resolve the uncertain delivery before replacing its chat.", "warn")
            return
        self.bind(role, page)
        self.staged.clear()

    def replace_cancelled_approval(self, role, page):
        """Explicitly recover a cancelled approval, never transfer or send it."""
        record = self.cancelled_full_for(role)
        if not record:
            return
        url = strip_url(page.url)
        cid = conv_id(url)
        if (page.is_closed() or not is_chatgpt(url) or not cid
                or same_chat(url, record["chat"]) or self.identity_conflict(role, url)
                or cid in self.state["retired"].get(role, [])):
            self.status("Choose a fresh, distinct saved conversation.", "warn")
            return
        ready, why = self.page_ready(page)
        rid = last_message(page)[0] if ready else None
        if (not ready or not rid or str(rid).startswith("p-") or page.is_closed()
                or not same_chat(page.url, url) or self.identity_conflict(role, page.url)
                or is_generating(page)):
            self.status("Finish the new role chat's setup first. " + why, "warn")
            return
        # Persist retirement, new binding, cancelled request evidence and stopped
        # continuation in one journal write. A failed save leaves old state intact.
        next_state = json.loads(json.dumps(self.state))
        old_cid = conv_id(record["chat"])
        retired = next_state["retired"].setdefault(role, [])
        if old_cid not in retired:
            retired.append(old_cid)
        next_state["urls"][role] = url
        next_state["last_cancelled_approval"] = dict(record, replacement_chat=url)
        next_state["stage"]["baseline"] = rid
        next_state["run_enabled"] = False
        reason = "Replacement assigned. The old approval was cancelled, not transferred."
        resume = "Give the new role chat your instructions manually, wait for its reply, then press Start."
        next_state["attention"] = {"kind": "stop", "reason": reason, "resume": resume,
                                   "role": role, "chat": url, "reply_id": rid}
        save_state(next_state)
        self.state = next_state
        self.pages[role] = page
        self.staged.clear()
        self.running = False
        self.paused = Attention("stop", reason, resume, role)
        self.push_tabs()
        self.push_stage()
        self.ui.put(("attention", reason + "\\n" + resume, "stop", role))
        self.ui.put(("running", False))
        self.status(reason + " " + resume, "warn")

    def after_bind(self, role, page):
        """A new chat now belongs to this role: carry the pending stage over to it."""
        st = self.state["stage"]
        p = st["pending"]
        kind = self.paused.kind if self.paused else None
        if p and p["target"] == role:                        # only unsent ordinary N can move
            if p["state"] != "queued" or p.get("approval") or p.get("own_draft_ok"):
                raise AssertionError("locked delivery cannot be transferred")
            p["dest_before"] = None
            p.pop("dest_chat", None)
        elif p and p["target"] != role:
            # Never clobber an in-flight handoff aimed at a different role.
            log(f"replace {role}: left pending {p.get('text')}→{p.get('target')} untouched")
        elif st["active"] == role and kind == "full":        # its N never got a reply: resend
            st["baseline"] = last_message(page)[0]
            st["pending"] = new_pending(role, st["source_role"], st["source_reply_id"])
        elif st["active"] == role:
            # Mid-run refresh: ignore the agent-prompt reply and send a fresh N to the new chat.
            # If paused for format/approval/stop, only move the baseline (no extra N).
            st["baseline"] = last_message(page)[0]
            if self.paused is None or kind in ("full", "changed", "window"):
                st["pending"] = new_pending(role, st["source_role"], st["source_reply_id"])
        resume = (self.state.get("run_enabled") is True and self.paused and self.paused.role == role
                  and kind not in ("approval", "stop", "none", "format", "delivery"))
        if resume:
            self.state["attention"] = None
        self.save()
        self.push_tabs()
        log(f"replace {role}")
        self.status(f"{role_label(role)} now uses the new chat.")
        if resume:
            self.paused = None
            self.running = True
            self.next_check = 0.0
            self.ui.put(("attention", "", "", None))
            self.ui.put(("running", True))

    # ---- finding a fresh pinned / refreshed chat for a full one
    def mark_retired(self, role, url=None):
        retired = self.state["retired"].setdefault(role, [])
        cid = conv_id(url or self.state["urls"].get(role) or "")
        if cid and cid not in retired:
            retired.append(cid)
            self.save()
        return retired

    # ---- auto-renew a full chat (preserve → new → paste prompt → rename → pin)
    def _click_title_menu(self, page):
        """Open the conversation menu from the header title button."""
        page.bring_to_front()
        page.keyboard.press("Escape")
        time.sleep(0.2)
        title = (page.title() or "").strip()
        btn = None
        if title and title.lower() not in ("chatgpt", "new chat"):
            loc = page.locator("main button").filter(has_text=re.compile("^" + re.escape(title) + "$", re.I))
            if loc.count() == 0:
                loc = page.locator("main button").filter(has_text=re.compile(re.escape(title[:24]), re.I))
            if loc.count() > 0 and loc.first.is_visible():
                btn = loc.first
        if btn is None:
            # Fallback: first main header-ish button that isn't New chat / Share.
            for i in range(min(page.locator("main button").count(), 12)):
                b = page.locator("main button").nth(i)
                try:
                    if not b.is_visible():
                        continue
                    aria = (b.get_attribute("aria-label") or "").lower()
                    text = (b.inner_text() or "").strip()
                    if aria in ("new chat", "share", "show sidebar", "close sidebar"):
                        continue
                    if text.lower() in ("", "share") or "new chat" in text.lower():
                        continue
                    if len(text) >= 2:
                        btn = b
                        break
                except Exception:
                    continue
        if btn is None:
            raise RuntimeError("could not find the chat title menu button")
        btn.click(timeout=8000)
        time.sleep(0.5)

    def _menu_item_texts(self, page):
        texts = []
        for i in range(page.locator('[role="menuitem"]').count()):
            try:
                texts.append((page.locator('[role="menuitem"]').nth(i).inner_text() or "").strip())
            except Exception:
                pass
        return texts

    def _click_menu_item(self, page, pattern):
        item = page.get_by_role("menuitem", name=re.compile(pattern, re.I))
        if item.count() == 0:
            item = page.locator('[role="menuitem"]').filter(has_text=re.compile(pattern, re.I))
        if item.count() == 0:
            raise RuntimeError(f"menu item not found: {pattern}; have {self._menu_item_texts(page)!r}")
        item.first.click(timeout=8000)
        time.sleep(0.4)

    def start_new_chat(self, page):
        """Open a fresh chat using the Elysia project new-chat control."""
        page.bring_to_front()
        page.keyboard.press("Escape")
        time.sleep(0.2)
        clicked = False
        for sel in (f'button[aria-label="{NEW_CHAT_IN_PROJECT}"]',
                    f'button[aria-label*="{NEW_CHAT_IN_PROJECT}" i]'):
            loc = page.locator(sel)
            for i in range(min(loc.count(), 6)):
                try:
                    b = loc.nth(i)
                    if b.is_visible():
                        b.click(timeout=8000)
                        clicked = True
                        log(f"clicked new chat via {sel}")
                        break
                except Exception:
                    continue
            if clicked:
                break
        if not clicked:
            return False
        end = time.time() + 45
        while time.time() < end:
            if is_chatgpt(page.url) and not conv_id(page.url):
                fresh = snapshot(page)
                if (fresh["composer"] and not fresh["loading"] and not fresh["draft"]
                        and not fresh["signed_out"] and not fresh["full"] and not fresh["generating"]
                        and fresh["id"] is None and count_user(page) == 0):
                    return True
            time.sleep(0.5)
        return False

    def rename_chat(self, page, name):
        self._click_title_menu(page)
        self._click_menu_item(page, r"^Rename\b")
        time.sleep(0.3)
        field = page.locator('input[aria-label="Chat title"]')
        if field.count() == 0:
            field = page.locator('[role="dialog"] input').first
        else:
            field = field.first
        field.click(timeout=5000)
        field.fill(name, timeout=8000)
        field.press("Enter", timeout=5000)
        time.sleep(0.8)
        log(f"renamed chat to {name!r}")

    def pin_current_chat(self, page):
        """Pin via the title menu. No-op if already pinned (Unpin is shown)."""
        self._click_title_menu(page)
        items = page.locator('[role="menuitem"]')
        texts = []
        for i in range(items.count()):
            try:
                texts.append((items.nth(i).inner_text() or "").strip())
            except Exception:
                texts.append("")
        joined = " | ".join(texts).lower()
        if re.search(r"\bunpin\b", joined):
            page.keyboard.press("Escape")
            log("chat already pinned")
            return True
        try:
            self._click_menu_item(page, r"^Pin\b")
            log("pinned chat via title menu")
            return True
        except Exception as e:
            page.keyboard.press("Escape")
            log(f"pin via title menu failed: {e}")
            return False

    def wait_prompt_answered(self, page, role, seconds=None):
        """Wait until the pasted agent prompt has a finished reply."""
        seconds = RENEW_REPLY_WAIT_SEC if seconds is None else seconds
        end = time.time() + seconds
        last_why = "still waiting"
        while time.time() < end:
            ok, why = self.page_ready(page)
            if ok:
                return True, ""
            last_why = why or last_why
            if "signed out" in (why or ""):
                return False, why
            left = int(end - time.time())
            if left % 30 < 3:
                self.status(f"Renewing {role_label(role)}: waiting for agent prompt reply "
                            f"({why}; ~{left}s left)…")
            time.sleep(2.0)
        return False, last_why

    def renew_full_chat(self, role):
        """Preserve the full chat; create, prompt, rename, pin and adopt a fresh chat."""
        if not AUTO_RENEW or self.locked_chat(role) is not None:
            return False
        prompt = load_agent_prompt(role)
        if not prompt:
            raise Attention(
                "setup",
                f"No agent prompt file for {role_label(role)}.",
                f"Add {AGENT_PROMPT_FILES.get(role, role + '.txt')} under agent_instructions\\, "
                "then press Start.",
                role)
        page = self.pages.get(role)
        if page is None or page.is_closed():
            page = self.claim_role_window(role)
        if page is None or page.is_closed():
            self.sidebar_note = f" (Auto-renew: no window available for {role}.)"
            return False

        old = strip_url(page.url)
        self.status(f"Auto-renewing full {role_label(role)} chat…")
        log(f"{role}: auto-renew begin old={conv_id(old)}")

        # Preserve the old conversation. Never delete history to make room.
        # Do not paste into an existing chat, an unsent draft, or a stale composer.
        saved = self.state["urls"].get(role)
        if (not conv_id(old) or not is_chatgpt(old) or not saved or not same_chat(old, saved)
                or not snapshot(page)["full"]):
            raise Attention("setup", "Cannot verify the old full chat identity.",
                            "Inspect the role window and replace it manually.", role)
        if not self.start_new_chat(page):
            raise Attention("setup", "Could not open a fresh chat.",
                            "The old chat was preserved. Replace the role chat manually.", role)
        fresh = snapshot(page)
        if (not is_chatgpt(page.url) or same_chat(page.url, old) or conv_id(page.url)
                or not fresh["composer"] or fresh["draft"] or fresh["id"] is not None
                or fresh["signed_out"] or fresh["full"] or fresh["generating"] or fresh["loading"]
                or count_user(page) != 0):
            raise Attention("setup", "Fresh chat could not be verified; no prompt was sent.",
                            "Inspect the role window and replace it manually.", role)

        # 3) Paste agent prompt and send.
        try:
            self.type_and_send(page, prompt, enter_only=False)
        except Exception as e:
            log(traceback.format_exc())
            raise Attention("setup", f"Renewal prompt delivery uncertain: {type(e).__name__}.",
                            "Inspect the new chat before replacing; no automatic retry.", role)
        log(f"{role}: agent prompt sent ({len(prompt)} chars)")

        # 4) Wait for the prompt reply to finish.
        ok, why = self.wait_prompt_answered(page, role)
        if not ok:
            raise Attention("setup", f"Renewal prompt reply not confirmed: {why}.",
                            "Inspect the new chat before replacing; no automatic retry.", role)
        if (not is_chatgpt(page.url) or not conv_id(page.url) or same_chat(page.url, old)
                or last_user_text(page) != prompt):
            raise Attention("setup", "New conversation identity or prompt not confirmed.",
                            "Inspect the new chat before replacing.", role)

        # 5) Rename to "N ROLE" and pin.
        name = role_label(role)
        try:
            self.rename_chat(page, name)
        except Exception as e:
            log(f"{role}: rename failed: {type(e).__name__}: {e}")
            self.sidebar_note = f" (Auto-renew: created chat but rename failed: {e}.)"
            # Still try to adopt; operator can rename manually.
        try:
            self.pin_current_chat(page)
        except Exception as e:
            log(f"{role}: pin failed: {type(e).__name__}: {e}")

        # 6) Adopt and continue.
        if not is_chatgpt(page.url) or not conv_id(page.url) or same_chat(page.url, old):
            raise Attention("setup", "Renewed conversation identity changed.",
                            "Inspect the role window and replace manually.", role)
        return self.adopt_page(role, page, "auto-renew")

    def page_ready(self, page):
        """True when a chat is finished answering and has at least one reply (agent prompt done)."""
        try:
            s1 = snapshot(page)
            if s1["signed_out"] or s1["full"] or s1["loading"] or s1["generating"]:
                return False, ("signed out" if s1["signed_out"] else
                               "already full" if s1["full"] else
                               "still loading" if s1["loading"] else "still responding")
            if s1["id"] is None:
                return False, "it has no reply yet (paste its agent prompt and let it answer)"
            time.sleep(STABLE_GAP)
            s2 = snapshot(page)
            if s2["generating"] or (s2["id"], s2["text"]) != (s1["id"], s1["text"]):
                return False, "it is still responding"
            if s2["full"]:
                return False, "it is already full"
            if s2["id"] is None:
                return False, "it has no reply yet (paste its agent prompt and let it answer)"
            return True, ""
        except Exception as e:
            return False, f"could not read it ({type(e).__name__})"

    def inspect_candidate(self, page, url):
        """Open the candidate in a temporary tab and say whether it is ready to become the agent."""
        tmp = page.context.new_page()
        try:
            tmp.goto(url, wait_until="domcontentloaded", timeout=60000)
            end = time.time() + 30
            while time.time() < end and composer(tmp) is None:
                time.sleep(1)
            ok, why = self.page_ready(tmp)
            return ok, why
        finally:
            tmp.close()

    def read_all_windows(self):
        """Read every open ChatGPT window (title, url, last line) so refreshes are visible."""
        briefs = []
        for page in self.chatgpt_pages():
            try:
                brief = page.evaluate(JS_WINDOW_BRIEF)
                brief["page"] = page
                briefs.append(brief)
            except Exception as e:
                log(f"window read failed: {type(e).__name__}: {e}")
        log(f"windows read={len(briefs)} " +
            ", ".join(f"{(b.get('title') or '?')[:24]}={conv_id(b.get('href')) or '-'}" for b in briefs))
        return briefs

    def pinned_links_for(self, page):
        try:
            data = page.evaluate(JS_SIDEBAR_LINKS)
        except Exception:
            return {"pinned": False, "links": []}
        return data

    def wait_page_ready(self, page, seconds=45):
        """Wait until navigation settles and a composer (or full-chat notice) is readable."""
        end = time.time() + seconds
        last_err = None
        while time.time() < end:
            try:
                if page.is_closed():
                    return False, "window closed during navigation"
                if page.evaluate("document.readyState") != "complete":
                    time.sleep(0.4)
                    continue
                if composer(page) is not None:
                    return True, ""
                # Full/limit pages have no composer; still usable for pin reading.
                snap = snapshot(page)
                if snap.get("full") or snap.get("id") is not None:
                    return True, ""
            except Exception as e:
                last_err = e
            time.sleep(0.5)
        return False, (f"page not ready ({type(last_err).__name__}: {last_err})"
                       if last_err else "page not ready")

    def adopt_page(self, role, page, how):
        """Bind this role to page (already open on the new chat) and continue from there."""
        self.require_binding(role, page.url)
        ok, why = self.wait_page_ready(page)
        if not ok:
            raise Attention("window", f"{role_label(role)} opened the new chat but {why}.",
                            "Wait for it to finish loading, then press Start.", role)
        if "/c/" not in (page.url or ""):
            raise Attention("setup", f"{role_label(role)}'s window is not on a saved chat yet.",
                            "Open the renewed pinned chat there, then press Start.", role)
        self.bind(role, page)
        self.diag_logged.discard(role)
        self._reload_fail_at.pop(role, None)
        log(f"{role}: adopted refreshed chat via {how} -> {conv_id(page.url)}")
        self.status(f"{role_label(role)} now uses the refreshed chat.")
        return True

    def adopt_refreshed_window(self, role, briefs=None):
        """If the operator refreshed this role's named window onto a new chat, adopt it."""
        if self.locked_chat(role) is not None:
            return False
        self.sidebar_note = ""
        retired = set(self.state["retired"].get(role, []))
        saved = self.state["urls"].get(role)
        if saved:
            retired.add(conv_id(saved) or "")
        briefs = briefs if briefs is not None else self.read_all_windows()
        named = []
        for b in briefs:
            title = b.get("title") or ""
            href = b.get("href") or ""
            cid = conv_id(href)
            if not cid or cid in retired:
                continue
            if not name_matches_role(title, role, strict=True):
                continue
            if saved and same_chat(href, saved):
                continue
            named.append(b)
        if not named:
            return False
        if len(named) > 1:
            raise Attention("sidebar", f"{role_label(role)}: found {len(named)} open windows named "
                            f"{role}.", "Close or rename the extras, then press Start.", role)
        page = named[0]["page"]
        ok, why = self.page_ready(page)
        if not ok:
            self.sidebar_note = f" (The '{role}' window already shows a new chat, but {why}.)"
            return False
        return self.adopt_page(role, page, "window-title")

    def reload_for_pins(self, page, role):
        """Reload the maxed-out window so a renewed pinned chat appears in the sidebar."""
        now = time.time()
        last_fail = self._reload_fail_at.get(role, 0)
        if now - last_fail < RELOAD_BACKOFF_SEC:
            wait = int(RELOAD_BACKOFF_SEC - (now - last_fail))
            self.sidebar_note = (f" (Skipped reload; last refresh timed out — retry in ~{wait}s.)")
            log(f"{role}: skipped pin reload (backoff {wait}s after prior failure)")
            return False
        if not self.ensure_browser(quiet=True):
            self.sidebar_note = " (CDP is down; cannot refresh the window yet.)"
            return False
        try:
            log(f"{role}: reloading window to re-read pinned chats")
            page.bring_to_front()
            page.reload(wait_until="domcontentloaded", timeout=60000)
            end = time.time() + 20
            while time.time() < end:
                try:
                    if page.evaluate("document.readyState") == "complete":
                        break
                except Exception:
                    pass
                time.sleep(0.4)
            time.sleep(1.2)  # let the pinned list hydrate after reload
            self._reload_fail_at.pop(role, None)
            return True
        except Exception as e:
            self._reload_fail_at[role] = now
            log(f"{role}: reload for pins failed: {type(e).__name__}: {e}")
            self.sidebar_note = " (Could not refresh the window to re-read pinned chats.)"
            return False

    def claim_role_window(self, role, briefs=None):
        """Find the browser window that should hold this role (title, or an unassigned home tab)."""
        briefs = briefs if briefs is not None else self.read_all_windows()
        page = self.pages.get(role)
        if page is not None and not page.is_closed():
            return page
        assigned = {id(p) for p in self.pages.values() if p is not None}
        for b in briefs:
            if name_matches_role(b.get("title") or "", role, strict=True):
                return b["page"]
        used_cids = {conv_id(u) for u in self.state["urls"].values() if u}
        orphans = []
        for b in briefs:
            p = b["page"]
            if id(p) in assigned:
                continue
            c = conv_id(b.get("href"))
            if c and c in used_cids:
                continue
            orphans.append(b)
        # Prefer a home/new-tab window (no /c/) — that's usually the refreshed role slot.
        orphans.sort(key=lambda b: (0 if not conv_id(b.get("href")) else 1,
                                    0 if (b.get("title") or "") == "ChatGPT" else 1))
        return orphans[0]["page"] if orphans else None

    def gather_pinned_links(self, briefs):
        """Merge pinned/sidebar links from every open window (one window's list can be stale)."""
        links, any_pinned = [], False
        seen = set()
        for b in briefs:
            data = self.pinned_links_for(b["page"])
            any_pinned = any_pinned or bool(data.get("pinned"))
            for link in data.get("links") or []:
                c = conv_id(link.get("href"))
                key = c or link.get("href")
                if not key or key in seen:
                    continue
                seen.add(key)
                links.append(link)
        return {"pinned": any_pinned, "links": links}

    def auto_replace(self, role):
        """Follow a refreshed named window, or a fresh pin named for this role."""
        if self.locked_chat(role) is not None:
            return False
        self.sidebar_note = ""
        briefs = self.read_all_windows()
        if self.adopt_refreshed_window(role, briefs):
            return True
        page = self.claim_role_window(role, briefs)
        if page is None or page.is_closed():
            self.sidebar_note = f" (No free window left to open the renewed '{role}' chat.)"
            return False
        retired = set(self.state["retired"].get(role, []))
        saved = self.state["urls"].get(role)
        if saved:
            retired.add(conv_id(saved) or "")
        # Read pins from every window first — the role window's sidebar is often stale/empty.
        data = self.gather_pinned_links(briefs)
        if not data["links"]:
            if not self.reload_for_pins(page, role):
                return False
            briefs = self.read_all_windows()
            if self.adopt_refreshed_window(role, briefs):
                return True
            page = self.claim_role_window(role, briefs) or page
            data = self.gather_pinned_links(briefs)
        if not data["links"]:
            note = (" (I can't see the chat list; keep a sidebar open, or refresh the "
                    f"'{role}' window onto the new chat.)")
            if page is not None and not page.is_closed():
                health = self.probe_dom(page)
                if health.get("dead"):
                    note = (" (ChatGPT page elements look missing — the site layout may have "
                            "changed. Details are in relay.log.)")
                if role not in self.diag_logged:
                    self.diag_logged.add(role)
                    self.dump_diag(role, page, health)
            self.sidebar_note = note
            return False
        strict = not data.get("pinned")
        found = {}
        for link in data["links"]:
            c = conv_id(link["href"])
            if c and c not in retired and name_matches_role(link["text"], role, strict=strict):
                found[c] = link["href"]
        # If still nothing fresh, reload the role window once and merge pins again.
        if not found:
            if self.reload_for_pins(page, role):
                briefs = self.read_all_windows()
                if self.adopt_refreshed_window(role, briefs):
                    return True
                page = self.claim_role_window(role, briefs) or page
                data = self.gather_pinned_links(briefs)
                strict = not data.get("pinned")
                for link in data["links"]:
                    c = conv_id(link["href"])
                    if c and c not in retired and name_matches_role(link["text"], role, strict=strict):
                        found[c] = link["href"]
        log(f"{role}: sidebar links={len(data['links'])} pinned_section={data.get('pinned')} "
            f"fresh={len(found)}")
        if not found:
            return False
        if len(found) > 1:
            raise Attention("sidebar", f"{role_label(role)}: found {len(found)} fresh chats named "
                            f"{role} in the chat list.", "Unpin or rename the extras, then press Start.",
                            role)
        # Prefer an already-open window on that fresh chat (do not reload; prompt reply stays).
        open_matches = [b for b in briefs if conv_id(b.get("href")) in found]
        open_matches.sort(key=lambda b: (
            0 if name_matches_role(b.get("title") or "", role, strict=True) else
            1 if name_matches_role(b.get("title") or "", role) else 2))
        for b in open_matches:
            ok, why = self.page_ready(b["page"])
            if ok:
                return self.adopt_page(role, b["page"], "pinned-open")
            self.sidebar_note = f" (A fresh '{role}' chat is open, but {why}.)"
        if open_matches and self.sidebar_note:
            # Still try navigating the role window if the open tab wasn't ready yet.
            pass
        else:
            self.sidebar_note = self.sidebar_note or ""
        # Not open yet (or open tab not ready): open it in this role's window and wait for the prompt.
        href = next(iter(found.values()))
        base = page.url if "chatgpt.com" in (page.url or "") else "https://chatgpt.com/"
        url = urljoin(base, href)
        self.require_binding(role, url)
        ok, why = self.inspect_candidate(page, url)
        if not ok:
            self.sidebar_note = f" (A fresh '{role}' chat exists, but {why}.)"
            return False
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        ok, why = self.wait_page_ready(page)
        if not ok:
            self.sidebar_note = f" (Opened the fresh '{role}' chat, but {why}.)"
            return False
        return self.adopt_page(role, page, "pinned-goto")

    def retry_full(self):
        if self.state.get("run_enabled") is not True:
            return
        a = self.paused
        if not a or a.kind != "full" or not a.role:
            return
        role = a.role
        try:
            adopted = self.auto_replace(role)
        except Attention as x:
            self.pause(x)
            return
        except Exception as e:
            log(traceback.format_exc())
            self.sidebar_note = f" (Error while switching: {type(e).__name__}: {e})"
            self.full_retry_at = time.time() + FULL_RETRY_INTERVAL_MIN * 60
            self.waiting(f"{role_label(role)}'s chat is full; will retry the renewed pin."
                         f"{self.sidebar_note}")
            return
        if not adopted and AUTO_RENEW:
            try:
                self.status(f"{role_label(role)} is full; no fresh pin — auto-renewing from "
                            "agent_instructions…")
                adopted = self.renew_full_chat(role)
            except Attention as x:
                self.pause(x)
                return
            except Exception as e:
                log(traceback.format_exc())
                self.sidebar_note = (self.sidebar_note or "") + \
                    f" (Auto-renew error: {type(e).__name__}: {e})"
                adopted = False
        if not adopted:
            self.full_retry_at = time.time() + FULL_RETRY_INTERVAL_MIN * 60
            self.waiting(f"{role_label(role)}'s chat is full; refreshed that window and still "
                         f"watching the pinned '{role}' list.{self.sidebar_note}")
            return
        self.step_guarded()

    # ---- start / pause / check now
    def set_interval(self, minutes):
        minutes = max(0.1, float(minutes))
        self.interval = minutes * 60
        self.state["interval"] = minutes

    def begin(self, minutes):
        self.set_interval(minutes)
        self.refresh_tabs()
        # Start is the only operation that restores operator run intent. A saved
        # approval/STOP needs a new reply in its original chat, not just a button click.
        if self.paused and (self.state.get("attention") or {}).get("cancelled_approval"):
            self.status("Select a fresh role chat and press Replace Chat first.", "warn")
            return
        if self.paused and self.paused.kind in ("approval", "stop", "none", "format", "delivery"):
            a = self.paused
            st = self.state["stage"]
            if a.kind == "delivery":
                resolved = st.get("pending") is None
            else:
                page = self.pages.get(a.role)
                saved, original_reply = self.protected_identity(a.role)
                rid = None
                if (page is not None and saved and not page.is_closed() and is_chatgpt(page.url)
                        and same_chat(page.url, saved) and not is_generating(page)):
                    rid, _ = last_message(page)
                resolved = bool(rid and not str(rid).startswith("p-") and rid != original_reply
                                and handled_key(saved, rid) not in st["handled"] and not st["pending"])
            if not resolved:
                self.state["run_enabled"] = True
                self.save()
                self.running = True  # attention still prevents sends and auto-renew
                self.ui.put(("running", False))
                self.status(a.reason + " " + a.resume, "warn")
                return
        if self.paused and self.paused.kind == "full" and AUTO_REPLACE:
            self.state["run_enabled"] = True
            self.save()
            self.running = True
            self.full_retry_at = 0.0
            self.ui.put(("running", False))
            self.status("Resuming full-chat recovery.")
            return
        missing = [r for r in ROLES if r not in self.pages]
        if missing and AUTO_REPLACE:
            for role in list(missing):
                try:
                    if self.auto_replace(role):
                        log(f"{role}: reclaimed on Start via pinned/refreshed chat")
                except Attention as a:
                    self.status(a.reason, "warn")
                except Exception as e:
                    log(f"reclaim {role} on Start failed: {e}")
            self.refresh_tabs()
            missing = [r for r in ROLES if r not in self.pages]
        if missing:
            p = self.state["stage"].get("pending") or {}
            if p.get("target") in missing and p.get("state") in ("sending", "unconfirmed"):
                self.state["run_enabled"] = True
                self.running = True
                self.pause(Attention("delivery", "Original delivery chat is unavailable.",
                                     "Reopen that conversation and resolve the uncertain send.", p["target"]))
                return
            self.status("Assign a chat to: " + ", ".join(missing), "warn")
            return
        st = self.state["stage"]
        if st["active"] is None and not st["pending"]:           # fresh start
            st["pending"] = new_pending(START_ROLE, None, None)
        self.state["run_enabled"] = True
        self.state["attention"] = None
        self.save()
        self.paused = None
        self.running = True
        self.next_check = 0.0
        self.ui.put(("attention", "", "", None))
        self.ui.put(("running", True))
        self.status("Running.")

    def pause_by_user(self):
        self.running = False
        self.state["run_enabled"] = False
        # Keep attention, handled identities and the delivery journal intact.
        self.save()
        self.ui.put(("running", False))
        self.status("Paused. Press Start to continue.")

    def check_now(self, minutes):
        if self.state.get("run_enabled") is not True:
            self.status("Paused. Press Start to continue.", "warn")
            return
        if self.paused and self.paused.kind in ("approval", "stop", "none", "format", "delivery", "full"):
            self.status("Resolve the current attention before checking.", "warn")
            return
        self.set_interval(minutes)
        st = self.state["stage"]
        if st["active"] is None and not st["pending"]:
            self.status("Press Start first.", "warn")
            return
        self.paused = None
        self._clear_attention_state()
        self.ui.put(("attention", "", "", None))
        self.step_guarded()
        if self.running:
            self.next_check = time.time() + self.interval

    def pause(self, att):
        previous = self.state.get("attention") or {}
        if previous.get("kind") in PROTECTED_ATTENTION and self.paused is not None:
            self.status(att.reason + " Original attention remains unresolved.", "warn")
            return
        self.paused = att
        self.next_beep = 0.0
        self.state["attention"] = {"kind": att.kind, "reason": att.reason,
                                  "resume": att.resume, "role": att.role}
        normalize_attention_identity(self.state)
        cancelled = getattr(att, "cancelled_approval", None)
        if cancelled is not None:
            self.state["attention"]["cancelled_approval"] = cancelled
            self.state["run_enabled"] = False
            self.running = False
        self.save()
        log(f"PAUSE {att.kind} {att.role or ''}")
        if att.kind == "full" and AUTO_REPLACE:
            self.full_retry_at = 0.0                 # look for the fresh chat right away
            beep(2)                                  # one alert, then it waits quietly
        self.ui.put(("attention", f"{att.reason}\n{att.resume}".strip(), att.kind, att.role))
        self.ui.put(("running", False))
        self.status("Stopped: needs your attention.", "error")
        if att.kind == "delivery":
            self.ui.put(("ask_delivery", att.role))

    # ---- one pass of the relay
    def step_guarded(self):
        if self.state.get("run_enabled") is not True or self.paused is not None:
            return
        try:
            self._step()
        except Attention as a:
            self.pause(a)
        except Exception as e:
            log(traceback.format_exc())
            self.pause(Attention("error", f"Unexpected error ({type(e).__name__}): {e}",
                                 "Fix the cause, then press Start."))

    def rematch(self, role):
        saved = self.state["urls"].get(role)
        for p in self.chatgpt_pages():
            if saved and same_chat(p.url, saved):
                self.require_binding(role, p.url)
                self.pages[role] = p
                if strip_url(p.url) != strip_url(saved):
                    self.state["urls"][role] = strip_url(p.url)
                    self.save()
                return p
        return None

    def page_for(self, role):
        if not self.ensure_browser():
            raise Attention("browser", "Lost the connection to the relay browser (closed or crashed).",
                            "Restart it, reopen the five chats, click Refresh windows, then Start.")
        saved = self.state["urls"].get(role)
        page = self.pages.get(role)
        locked = self.locked_chat(role)
        if locked is not None:
            # Only rematch the original conversation; never substitute a new role window.
            if not conv_id(locked) or not saved or not same_chat(saved, locked):
                self.require_binding(role, saved or "")
            if page is None or page.is_closed() or not same_chat(page.url, locked):
                page = self.rematch(role)
            if page is None or page.is_closed() or not same_chat(page.url, locked):
                self.require_binding(role, "")
            if not is_chatgpt(page.url):
                self.require_binding(role, "")
            self.require_binding(role, page.url)
            return page
        if page is None or not saved:
            if AUTO_REPLACE:
                try:
                    if self.auto_replace(role):
                        page = self.pages.get(role)
                        saved = self.state["urls"].get(role)
                except Attention:
                    raise
                except Exception as e:
                    log(f"auto_replace while reclaiming {role}: {e}")
            if page is None or not saved:
                raise Attention("setup", f"{role_label(role)} has no chat assigned.",
                                "Assign it, then press Start.", role)
        if page.is_closed() or not same_chat(page.url, saved):
            old = page
            page = self.rematch(role)                # same conversation in another window still counts
            if page is None:
                if AUTO_REPLACE:
                    try:
                        # Home tab after refresh, or a renewed pin visible in another sidebar.
                        if self.auto_replace(role):
                            page = self.pages.get(role)
                    except Attention:
                        raise
                    except Exception as e:
                        log(f"auto_replace after URL change failed: {e}")
                if page is None:
                    if old is not None and not old.is_closed() and is_chatgpt(old.url):
                        if AUTO_REPLACE and name_matches_role(
                                (old.title() if not old.is_closed() else "") or "", role):
                            ok, why = self.page_ready(old)
                            if ok:
                                self.adopt_page(role, old, "same-window-refresh")
                                page = old
                            else:
                                raise Attention("changed", f"{role_label(role)}'s window now shows a "
                                                f"different conversation, but {why}.",
                                                full_resume(role), role)
                        else:
                            raise Attention("changed", f"{role_label(role)}'s window now shows a "
                                            "different conversation.",
                                            "Navigate it back, or pick the new chat and press "
                                            "Replace Chat.", role)
                    else:
                        raise Attention("window", f"{role_label(role)}'s window is closed or not on "
                                        "its chat.",
                                        "Reopen the chat, click Refresh windows, then Start.", role)
        if not is_chatgpt(page.url):
            raise Attention("signedout", f"{role_label(role)}'s window left ChatGPT (signed out?).",
                            "Sign in there, then press Start.", role)
        self.require_binding(role, page.url)
        return page

    def check_flags(self, role, snap):
        if snap["signed_out"]:
            raise Attention("signedout", f"{role_label(role)} looks signed out.",
                            "Sign in in that window, then press Start.", role)

    def wait_for_composer(self, page, tries=5, gap=1.0):
        for _ in range(tries):
            if composer(page) is not None:
                return True
            time.sleep(gap)
        return False

    def probe_dom(self, page):
        """Lightweight check that ChatGPT selectors still match something useful."""
        health = {"composer": False, "assistant": False, "sidebar_links": 0, "pinned": False,
                  "dead": False}
        try:
            health["composer"] = composer(page) is not None
            health["assistant"] = find_all(page, ASSISTANT_SELECTORS) is not None
            data = page.evaluate(JS_SIDEBAR_LINKS)
            health["sidebar_links"] = len(data.get("links") or [])
            health["pinned"] = bool(data.get("pinned"))
        except Exception as e:
            health["error"] = f"{type(e).__name__}: {e}"
        health["dead"] = not (health["composer"] or health["assistant"] or health["sidebar_links"])
        return health

    def controls_missing(self, role, page):
        health = self.probe_dom(page)
        self.dump_diag(role, page, health)
        tip = ("Make sure the chat is open and loaded (details are in relay.log), then press Start.")
        if health.get("dead"):
            tip = ("ChatGPT's page layout may have changed — check SETTINGS selectors / relay.log, "
                   "then press Start.")
        return Attention("controls", f"Can't find the chat box in {role_label(role)}'s window.",
                         tip, role)

    def dump_diag(self, role, page, health=None):
        """Log a short probe summary always; dump DOM trees only when the page looks broken."""
        try:
            if health is None:
                health = self.probe_dom(page)
            log(f"DOM probe {role}: {json.dumps(health, sort_keys=True)}")
            if not health.get("dead") and health.get("sidebar_links", 0) > 0:
                return
            got_pinned = False
            for name, sel in (("TRANSCRIPT", "[data-rail-chat-transcript]"), ("COMPOSER", "@composer"),
                              ("PINNED", "@pinned"), ("SIDEBAR", "nav")):
                if name == "SIDEBAR" and got_pinned:
                    continue
                tree = page.evaluate(JS_TREE, {"sel": sel, "depth": 14, "cap": 150,
                                               "links": name in ("PINNED", "SIDEBAR")})
                if tree:
                    log(f"{name} {role}\n{tree}")
                    got_pinned = got_pinned or name == "PINNED"
        except Exception as e:
            log(f"diagnostics failed: {e}")

    def stable_snapshot(self, page, role):
        """A snapshot of a finished chat, or None if it is still busy."""
        s1 = snapshot(page)
        self.check_flags(role, s1)
        if s1["loading"]:
            self.waiting(f"{role_label(role)}'s page is still loading.")
            return None
        if s1["generating"]:
            # Stop button absent + unchanged text => stuck in_progress attribute, treat as done.
            if stop_visible(page):
                self.waiting(f"{role_label(role)} is still responding; leaving it alone.")
                return None
            time.sleep(STABLE_GAP)
            s1b = snapshot(page)
            if s1b["generating"] and stop_visible(page):
                self.waiting(f"{role_label(role)} is still responding; leaving it alone.")
                return None
            if (s1b["id"], s1b["text"]) != (s1["id"], s1["text"]):
                self.waiting(f"{role_label(role)}'s reply is still changing; leaving it alone.")
                return None
            s1 = s1b
            s1["generating"] = False
        if not s1["composer"] and not s1["full"]:
            if not self.wait_for_composer(page):
                raise self.controls_missing(role, page)
            s1 = snapshot(page)
            s1["generating"] = False if not stop_visible(page) else s1["generating"]
        time.sleep(STABLE_GAP)
        s2 = snapshot(page)
        if stop_visible(page) or (s2["id"], s2["text"]) != (s1["id"], s1["text"]):
            self.waiting(f"{role_label(role)}'s reply is still changing; leaving it alone.")
            return None
        s2["generating"] = False
        if not s2["composer"] and not s2["full"]:
            self.waiting(f"{role_label(role)}'s chat box is not ready yet.")
            return None
        return s2

    def _step(self):
        st = self.state["stage"]
        # Every check: read all windows + pinned names so a refreshed role window is noticed.
        if AUTO_REPLACE and (st["active"] or st["pending"]):
            try:
                briefs = self.read_all_windows()
                watch = {st["active"]} if st["active"] else set()
                if st["pending"]:
                    watch.add(st["pending"]["target"])
                for role in [r for r in ROLES if r in watch]:
                    if self.locked_chat(role) is not None:
                        continue
                    saved = self.state["urls"].get(role)
                    page = self.pages.get(role)
                    if page is not None and not page.is_closed() and saved and \
                            strip_url(page.url) == saved:
                        continue
                    if self.adopt_refreshed_window(role, briefs):
                        briefs = self.read_all_windows()
            except Attention:
                raise
            except Exception as e:
                log(f"window scan failed: {e}")
        if st["pending"]:
            self.deliver()
            if st["pending"]:
                return
        role = st["active"]
        if role is None:
            return
        page = self.page_for(role)
        snap = self.stable_snapshot(page, role)
        if snap is None:
            return
        rid, text = snap["id"], snap["text"]
        key = handled_key(self.state["urls"][role], rid)  # chat + reply id
        handled = set(st.get("handled") or [])
        pending = st.get("pending")
        # Same NEXT may be retried if deliver never finalized (legacy builds marked handled early).
        if pending and pending.get("source_role") == role and pending.get("source_reply_id") == rid:
            self.deliver()
            return
        if rid is None or rid == st["baseline"] or key in handled:
            if snap["full"]:
                raise Attention("full", f"{role_label(role)}'s conversation has reached its limit "
                                "before it replied.", full_resume(role), role)
            self.waiting(f"Waiting for a new reply from {role_label(role)}.")
            return
        c = classify(text)
        if c["kind"] == "next":
            # Provisional ChatGPT ids (p-*) often rewrite to a final uuid; wait so we don't
            # hand off twice or mark the wrong identity.
            if isinstance(rid, str) and rid.startswith("p-"):
                self.waiting(f"{role_label(role)}'s reply is still settling; leaving it alone.")
                return
            # Do NOT mark handled until finalize — otherwise a failed/interrupted deliver
            # permanently skips this NEXT and the relay waits forever.
            st["pending"] = new_pending(c["role"], role, rid)
            st["pending"]["source_chat"] = self.state["urls"][role]
            self.save()
            log(f"queue {role} -> {c['role']} (reply {rid})")
            self.deliver()
            return
        # Everything else stops for the operator. The reply is consumed, so a later reply
        # in the same chat (after the operator answers) is what continues the relay.
        st["handled"] = normalize_handled((st.get("handled") or []) + [key])
        st["baseline"] = rid
        # pause() saves the consumed reply and its attention in the same journal write.
        # Routine NEXT handoffs remain automatic; genuine approval requests do not.
        resume = (f"Answer in the {role_label(role)} chat, then press Start. The relay continues "
                  "from its next reply and sends no extra N.")
        if c["kind"] == "approval":
            raise Attention("approval", f"{role_label(role)} needs you ({c['detail']}). "
                            f"{explain(text)}", resume + " Or click Approve.", role)
        if c["kind"] == "stop":
            raise Attention("stop", f"{role_label(role)} says {c['detail']}. {explain(text)}",
                            resume, role)
        if c["kind"] == "none":
            raise Attention("none", f"{role_label(role)} says NEXT: NONE. {explain(text)}",
                            resume, role)
        raise Attention("format", f"{role_label(role)}'s reply does not end with a valid NEXT line "
                        f"(last line: '{c['last'][:60]}').",
                        f"Ask {role} to restate it, or reply yourself, then press Start. The relay "
                        "continues from its next reply.", role)

    # ---- sending N exactly once
    def deliver(self):
        st = self.state["stage"]
        p = st["pending"]
        target = p["target"]
        if p.get("approval") and p.get("auto"):
            # A legacy journal may contain a blanket automatic approval. Never
            # retry it, even if a previous send is uncertain.
            st["active"] = target
            st["baseline"] = p.get("source_reply_id")
            st["pending"] = None
            # pause() persists the stopped journal and its attention atomically.
            raise Attention("stop", "Legacy automatic approval halted; no approval was sent by this attempt.",
                            "Inspect the chat for a prior send. Respond manually before resuming.", target)
        page = self.page_for(target)
        self.require_binding(target, page.url)
        if p["state"] in ("sending", "unconfirmed"):         # a send may already have happened
            # Legacy journals used the saved role URL. Pin it before inspecting receipt evidence.
            if not p.get("dest_chat"):
                p["dest_chat"] = self.state["urls"][target]
                self.save()
            if landed(page, p):
                self.finalize(p)
                return
            raise Attention("delivery", f"Not sure whether {NUDGE_TEXT} reached {role_label(target)}.",
                            f"Look at the {role_label(target)} chat and answer the question.", target)

        snap = snapshot(page)
        self.check_flags(target, snap)
        # A queued handoff has no send evidence. An older N or assistant reply
        # cannot acknowledge it; wait for a busy chat, then journal a new send.
        if stop_visible(page):
            self.waiting(f"{role_label(target)} is answering; waiting.")
            return

        if snap["loading"] or snap["generating"]:
            if snap["generating"] and not stop_visible(page):
                time.sleep(STABLE_GAP)
                snap2 = snapshot(page)
                if not stop_visible(page) and (snap2["id"], snap2["text"]) == (snap["id"], snap["text"]):
                    snap = snap2
                    snap["generating"] = False
                else:
                    self.waiting(f"{role_label(target)} is busy; {NUDGE_TEXT} waits until it is ready.")
                    return
            if snap["loading"] or snap["generating"]:
                self.waiting(f"{role_label(target)} is busy; {NUDGE_TEXT} waits until it is ready.")
                return
        if snap["full"] and p.get("approval"):
            # Only a never-attempted, explicit approval can be cancelled for replacement.
            # A previously uncertain retry must retain its original journal.
            chat = p.get("dest_chat")
            rid = p.get("source_reply_id")
            if (p.get("state") != "queued" or p.get("own_draft_ok") or p.get("dest_before")
                    or p.get("auto") or p.get("text") != APPROVE_TEXT
                    or p.get("source_role") != target or not rid or not chat
                    or not conv_id(chat) or not same_chat(chat, p.get("source_chat"))
                    or not same_chat(chat, self.state["urls"].get(target))
                    or st["active"] != target or st["baseline"] != rid):
                raise Attention("delivery", "Approval cannot be sent in this full chat.",
                                "Inspect the original delivery; do not replace an uncertain send.", target)
            st["pending"] = None
            att = Attention("stop", f"{role_label(target)}'s conversation is full. "
                            "The approval was cancelled before sending.",
                            "Set up a fresh role chat, select it, press Replace Chat, then "
                            "give it instructions manually and press Start after its reply.", target)
            att.cancelled_approval = {"outcome": "cancelled_before_send_full",
                                      "role": target, "chat": chat, "reply_id": rid}
            # pause() persists the cancellation and its attention together.
            raise att
        if snap["full"]:
            raise Attention("full", f"{role_label(target)}'s conversation has reached its limit.",
                            full_resume(target), target)
        if not snap["composer"]:
            if not self.wait_for_composer(page):
                raise self.controls_missing(target, page)
            snap = snapshot(page)
        enter_only = False
        if snap["draft"]:
            if p.get("own_draft_ok") and snap["draft"] == p["text"]:
                enter_only = True                              # our own typed N, never submitted
            else:
                raise Attention("draft", f"{role_label(target)} has an unsent draft in its chat box. "
                                "It was left untouched.", "Send or clear the draft yourself, then "
                                "press Start.", target)

        before = user_receipt(page)
        if before is None:
            raise Attention("controls", "Cannot establish the delivery receipt baseline.",
                            "Wait for the original chat to load, then press Start.", target)
        p["dest_before"] = {"reply_id": last_message(page)[0], "user_count": before["count"],
                            "user_selector": before["selector"]}
        p["dest_chat"] = self.state["urls"][target]
        self.require_binding(target, page.url)
        if not same_chat(page.url, p["dest_chat"]):
            raise Attention("changed", "Destination changed before sending.", "Reopen its original chat.", target)
        p["state"] = "sending"
        self.save()                                            # journal BEFORE touching the chat
        self.type_and_send(page, p["text"], enter_only)
        if self.confirm_landed(page, p):
            self.finalize(p)
            return
        p["state"] = "unconfirmed"
        self.save()
        raise Attention("delivery", f"Sent {NUDGE_TEXT} to {role_label(target)} but could not "
                        "confirm it arrived.", f"Look at the {role_label(target)} chat and answer "
                        "the question.", target)

    def type_and_send(self, page, text, enter_only=False):
        page.bring_to_front()
        box = composer(page)
        if box is None:
            raise Attention("controls", "The chat box disappeared while sending.", "Press Start.")
        try:
            box.click(timeout=10000)
        except Exception:
            box = composer(page)
            if box is None:
                raise Attention("controls", "The chat box disappeared while sending.", "Press Start.")
            box.click(timeout=10000, force=True)
        if not enter_only:
            box.fill(text, timeout=10000)
        box.press("Enter", timeout=10000)

    def confirm_landed(self, page, p):
        end = time.time() + CONFIRM_FIRST
        while time.time() < end:
            try:
                if landed(page, p):
                    return True
            except Exception:
                pass
            time.sleep(0.3)
        if p.get("dest_chat") and not same_chat(page.url, p["dest_chat"]):
            return False
        self.require_binding(p["target"], page.url)
        current = user_receipt(page)
        before = p.get("dest_before")
        if not comparable_receipt(before, current) or current["count"] != before["user_count"]:
            return False  # uncertain observation: do not attempt a second send
        box = composer(page)                    # Enter did not send: use the Send button, once
        if box is not None and composer_text(box) == p["text"]:
            for fr in page.frames:
                btn = fr.locator(SEND_BUTTON).first
                try:
                    if btn.is_visible():
                        btn.click(timeout=5000)
                        break
                except Exception:
                    pass
        end = time.time() + CONFIRM_SECOND
        while time.time() < end:
            try:
                if landed(page, p):
                    return True
            except Exception:
                pass
            time.sleep(0.3)
        return False

    def finalize(self, p):
        st = self.state["stage"]
        st["active"] = p["target"]
        st["baseline"] = (p.get("dest_before") or {}).get("reply_id")
        st["source_role"], st["source_reply_id"] = p["source_role"], p["source_reply_id"]
        st["pending"] = None
        # Mark the source reply handled only after N actually landed.
        src = p["source_role"] or "Start"
        src_rid = p.get("source_reply_id")
        if src in ROLES and src_rid:
            src_url = p.get("source_chat") or self.state["urls"].get(src) or ""
            st["handled"] = normalize_handled(
                (st.get("handled") or []) + [handled_key(src_url, src_rid)])
        if p.get("approval"):
            who = "automatically" if p.get("auto") else "by you"
            self.state["last_handoff"] = (f"{datetime.now():%Y-%m-%d %H:%M}  {p['text']} sent to "
                                          f"{p['target']} {who}")
        else:
            st["auto_approvals"] = 0
            self.state["last_handoff"] = (f"{datetime.now():%Y-%m-%d %H:%M}  {src} -> "
                                          f"{p['target']} (sent {p['text']})")
        self.save()
        log(f"handoff {src} -> {p['target']}")
        self.push_stage()
        self.waiting(f"Sent {p['text']} to {role_label(p['target'])}.")

    def approve(self):
        """Send APPROVE_TEXT to the chat that asked. Only after the operator clicked Approve and
        confirmed. It goes through the same journaled, confirmed send as N, so it cannot double."""
        if self.state.get("run_enabled") is not True:
            self.status("Paused. Press Start before approving.", "warn")
            return
        a = self.paused
        st = self.state["stage"]
        if not a or a.kind != "approval" or not a.role or st["pending"]:
            self.status("Nothing is waiting for your approval.", "warn")
            return
        chat, rid = self.protected_identity(a.role)
        page = self.pages.get(a.role)
        if (not chat or page is None or page.is_closed() or not is_chatgpt(page.url)
                or not same_chat(page.url, chat) or is_generating(page) or last_message(page)[0] != rid):
            self.status("Original approval request is not visible and unchanged. Reopen it or answer manually.", "warn")
            return
        p = new_pending(a.role, a.role, rid)
        p["text"], p["approval"] = APPROVE_TEXT, True
        p["source_chat"] = p["dest_chat"] = chat
        st["pending"] = p
        self.state["attention"] = None
        self.save()
        log(f"approval requested by operator for {a.role}")
        self.paused = None
        self.running = True
        self.ui.put(("attention", "", "", None))
        self.ui.put(("running", True))
        self.step_guarded()
        if self.running and not self.paused:
            self.next_check = time.time() + self.interval

    def resolve_delivery(self, arrived):
        if self.state.get("run_enabled") is not True:
            self.status("Paused. Press Start before resolving delivery.", "warn")
            return
        if not self.paused or self.paused.kind != "delivery":
            self.status("No uncertain delivery is waiting for confirmation.", "warn")
            return
        p = self.state["stage"]["pending"]
        if not p:
            return
        target = p["target"]
        bound = p.get("dest_chat") or self.state["urls"].get(target)
        if not bound or not conv_id(bound) or not same_chat(bound, self.state["urls"].get(target)):
            self.status("Original delivery identity is missing or inconsistent. Inspect the journal before resolving.", "warn")
            return
        p["dest_chat"] = bound
        if arrived:
            self.finalize(p)
        else:
            p["state"], p["dest_before"], p["own_draft_ok"] = "queued", None, True
        self.state["attention"] = None
        self.save()
        self.paused = None
        self.running = True
        self.next_check = 0.0
        self.ui.put(("attention", "", "", None))
        self.ui.put(("running", True))


# ---------------------------------------------------------------- window
class App:
    def __init__(self, root):
        self.root = root
        root.title("Five-Chat Relay")
        root.resizable(False, False)
        self.q = queue.Queue()
        self.worker = Worker(self.q)
        pad = {"padx": 6, "pady": 3}
        frm = ttk.Frame(root, padding=10)
        frm.grid()
        ttk.Label(frm, text="Chat for each role", font=("Segoe UI", 10, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w")
        self.combos, self.vars = {}, {}
        for i, role in enumerate(ROLES, start=1):
            ttk.Label(frm, text=role_label(role), width=15).grid(row=i, column=0, sticky="w", **pad)
            var = tk.StringVar()
            cb = ttk.Combobox(frm, textvariable=var, state="readonly", width=58)
            cb.grid(row=i, column=1, **pad)
            cb.bind("<<ComboboxSelected>>",
                    lambda e, r=role, v=var: self.worker.cmds.put(("choose", r, v.get())))
            ttk.Button(frm, text="Show", width=6,
                       command=lambda r=role: self.worker.cmds.put(("show", r))).grid(
                row=i, column=2, **pad)
            self.combos[role], self.vars[role] = cb, var

        r = len(ROLES) + 1
        self.active_var = tk.StringVar(value="(not started)")
        self.interval_var = tk.StringVar(value=str(DEFAULT_INTERVAL_MIN))
        ttk.Label(frm, text="Active role", width=15).grid(row=r, column=0, sticky="w", **pad)
        ttk.Label(frm, textvariable=self.active_var, font=("Segoe UI", 10, "bold")).grid(
            row=r, column=1, sticky="w", **pad)
        ttk.Label(frm, text="Check every (min)", width=15).grid(row=r + 1, column=0, sticky="w", **pad)
        iv = ttk.Frame(frm)
        iv.grid(row=r + 1, column=1, sticky="w", **pad)
        self.interval_entry = ttk.Entry(iv, textvariable=self.interval_var, width=8)
        self.interval_entry.grid(row=0, column=0)
        self.auto_var = tk.BooleanVar(value=False)
        ttk.Label(iv, text="Approval requests require confirmation").grid(row=0, column=1, padx=(14, 0))
        ttk.Label(frm, text="Status", width=15).grid(row=r + 2, column=0, sticky="nw", **pad)
        self.status = ttk.Label(frm, text="Starting...", wraplength=440, justify="left")
        self.status.grid(row=r + 2, column=1, columnspan=2, sticky="w", **pad)
        ttk.Label(frm, text="Detail", width=15).grid(row=r + 3, column=0, sticky="nw", **pad)
        self.ops = ttk.Label(frm, text="Pending: none | CDP …", wraplength=440, justify="left",
                             foreground="#555555")
        self.ops.grid(row=r + 3, column=1, columnspan=2, sticky="w", **pad)
        ttk.Label(frm, text="Needs attention", width=15).grid(row=r + 4, column=0, sticky="nw", **pad)
        self.attention = ttk.Label(frm, text="Nothing", wraplength=440, justify="left")
        self.attention.grid(row=r + 4, column=1, columnspan=2, sticky="w", **pad)
        ttk.Label(frm, text="Last handoff", width=15).grid(row=r + 5, column=0, sticky="nw", **pad)
        self.handoff = ttk.Label(frm, text="None yet", wraplength=440, justify="left")
        self.handoff.grid(row=r + 5, column=1, columnspan=2, sticky="w", **pad)

        bar = ttk.Frame(frm)
        bar.grid(row=r + 6, column=0, columnspan=3, pady=(10, 0))
        self.btn_start = ttk.Button(bar, text="Start", command=lambda: self.send("start"))
        self.btn_pause = ttk.Button(bar, text="Pause", command=lambda: self.worker.cmds.put(("pause",)))
        self.btn_check = ttk.Button(bar, text="Check Now", command=lambda: self.send("check"))
        self.btn_approve = ttk.Button(bar, text="Approve", command=self.on_approve)
        self.btn_replace = ttk.Button(bar, text="Replace Chat",
                                      command=lambda: self.worker.cmds.put(("replace",)))
        self.btn_refresh = ttk.Button(bar, text="Refresh windows",
                                      command=lambda: self.worker.cmds.put(("refresh",)))
        self.att_kind, self.att_role, self.att_text = "", None, ""
        for i, b in enumerate((self.btn_start, self.btn_pause, self.btn_check, self.btn_approve,
                               self.btn_replace, self.btn_refresh)):
            b.grid(row=0, column=i, padx=4)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(250, self.poll)
        self.worker.start()

    def send(self, name):
        try:
            minutes = float(self.interval_var.get())
        except ValueError:
            self.show_status("Check interval must be a number of minutes.", "warn")
            return
        self.worker.cmds.put((name, minutes))

    def on_approve(self):
        if self.att_kind != "approval" or not self.att_role:
            self.show_status("Nothing is waiting for your approval.", "warn")
            return
        if messagebox.askokcancel(
                "Send approval?",
                f"Send '{APPROVE_TEXT}' to {role_label(self.att_role)}?\n\n{self.att_text}"):
            self.worker.cmds.put(("approve",))

    def on_close(self):
        self.worker.cmds.put(("quit",))
        self.root.destroy()

    def show_status(self, text, level="info"):
        color = {"error": "#c00000", "warn": "#b36b00"}.get(level, "black")
        self.status.config(text=text, foreground=color)

    def poll(self):
        try:
            while True:
                m = self.q.get_nowait()
                kind = m[0]
                if kind == "status":
                    self.show_status(m[1], m[2])
                elif kind == "ops":
                    self.ops.config(text=m[1])
                elif kind == "attention":
                    self.att_text, self.att_kind, self.att_role = m[1], m[2], m[3]
                    self.attention.config(text=m[1] or "Nothing",
                                          foreground="#c00000" if m[1] else "black")
                elif kind == "handoff":
                    self.handoff.config(text=m[1])
                elif kind == "active":
                    self.active_var.set(m[1])
                elif kind == "interval":
                    self.interval_var.set(str(m[1]))
                elif kind == "auto":
                    self.auto_var.set(m[1])
                elif kind == "running":
                    self.interval_entry.config(state="disabled" if m[1] else "normal")
                elif kind == "tabs":
                    for role in ROLES:
                        self.combos[role].config(values=m[1])
                        self.vars[role].set(m[2].get(role, ""))
                elif kind == "ask_delivery":
                    self.ask_delivery(m[1])
        except queue.Empty:
            pass
        self.root.after(250, self.poll)

    def ask_delivery(self, role):
        answer = messagebox.askyesnocancel(
            "Did it arrive?",
            f"Look at the {role_label(role)} chat.\n\nDid the {NUDGE_TEXT} arrive there?\n\n"
            f"Yes = it arrived\nNo = it did not (send it again)\nCancel = decide later")
        if answer is not None:
            self.worker.cmds.put(("delivery", answer))


def main():
    if tk is None:
        raise SystemExit("Tkinter is missing from this Python install.")
    root = tk.Tk()
    if not acquire_single_instance():
        messagebox.showinfo("Five-Chat Relay", "The relay is already running.")
        return
    try:
        import playwright  # noqa: F401
    except ImportError:
        messagebox.showerror("Five-Chat Relay", "Playwright is not installed. Run install.bat first.")
        return
    App(root)
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log(traceback.format_exc())
        try:
            messagebox.showerror("Five-Chat Relay", traceback.format_exc()[-800:])
        except Exception:
            pass
