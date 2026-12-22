"""Actual contained route, synthetic memory only; no server/listener/providers."""
import copy
import hashlib
import json
import re
import shutil
import subprocess
import threading

import pytest

from test_control_panel_restricted_runtime import _auth, _memory, _panel

ROUTE = "/api/memory/export-current-facts"
CONFIRM = {"confirm": "download-current-facts"}
LINKS = "approved_semantic_links_v1"
OLD = "Synthetic harbor lighthouse is red."
NEW = "Synthetic harbor lighthouse is blue."
LABEL = {"concept": "lighthouse", "aliases": ["harbor beacon"],
         "project_id": "harbor", "state": "selected_existing"}
PROPOSAL = {"concept": "unused", "aliases": ["unreviewed marker"], "state": "candidate_proposed"}


def setup(root, *, host="127.0.0.1", contained=True):
    path = root / "memory.json"
    panel = _panel(_memory(path), host=host, config={
        "contained_startup": contained, "disposable_root": str(root)})
    return panel, path


def save(panel, statement=OLD, **extra):
    response = panel.app.test_client().post("/api/restricted/v1/facts",
        json={"statement": statement, **extra}, headers=_auth(panel))
    assert response.status_code == 201, response.json
    return response.json["fact"]["fact_id"]


def correct(panel, fact_id, statement=NEW, **extra):
    response = panel.app.test_client().post(
        "/api/restricted/v1/facts/" + fact_id + "/corrections",
        json={"statement": statement, **extra}, headers=_auth(panel))
    assert response.status_code == 200, response.json


def export(panel):
    return panel.app.test_client().post(ROUTE, json=CONFIRM, headers=_auth(panel))


def files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def assert_refusal(response, status):
    assert response.status_code == status
    assert "Content-Disposition" not in response.headers
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert OLD not in response.text and NEW not in response.text


def test_current_export_after_correction_and_reopen(tmp_path, caplog):
    panel, path = setup(tmp_path)
    fact = save(panel, **{LINKS: [dict(LABEL, aliases=["old beacon"])]})
    correct(panel, fact, **{LINKS: [LABEL, PROPOSAL]})
    second = save(panel, "Synthetic independent current statement.")
    data = json.loads(path.read_text())
    data.append({"category": "document", "thought": "PRIVATE-UNRELATED-SYNTHETIC",
                 "metadata": {"secret": "SYNTHETIC-SECRET"}})
    path.write_text(json.dumps(data))
    panel, _ = setup(tmp_path)
    memory = panel._restricted_adapter().memory
    before, digest, log = files(tmp_path), memory._primary_digest, copy.deepcopy(memory.memory_log)
    response = export(panel)
    assert response.status_code == 200, response.text
    assert response.headers["Content-Disposition"] == 'attachment; filename="elysia-current-facts.json"'
    assert response.headers["Content-Type"] == "application/json"
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    packet = response.json
    assert set(packet) == {"schema", "facts", "facts_sha256"}
    assert packet["schema"] == "elysia.current-facts.v1"
    rows = packet["facts"]
    assert [r["fact_id"] for r in rows] == sorted([fact, second])
    row = next(r for r in rows if r["fact_id"] == fact)
    assert row == {"fact_id": fact, "revision": 2, "operation": "correct", "statement": NEW,
                   "source_sha256": hashlib.sha256(NEW.encode()).hexdigest(),
                   "labels": [{k: LABEL[k] for k in ("concept", "aliases", "project_id")}]}
    from project_guardian.local_memory_chat import canonical
    assert packet["facts_sha256"] == hashlib.sha256(canonical(rows).encode()).hexdigest()
    for secret in (OLD, "old beacon", "unreviewed marker", "PRIVATE-UNRELATED-SYNTHETIC",
                   "SYNTHETIC-SECRET", "approving_actor", "authenticated_operator",
                   panel._dashboard_operator_token()):
        assert secret not in response.text and secret not in caplog.text
    assert export(panel).data == response.data
    assert before == files(tmp_path)
    assert memory._primary_digest == digest and memory.memory_log == log


@pytest.mark.parametrize("kind", ["missing", "wrong", "peer", "bind", "legacy", "host",
                                   "origin", "host-userinfo", "fetch-site", "get", "query", "duplicate", "extra",
                                   "wrong-confirm", "array", "invalid", "nonfinite", "oversize", "mime", "charset"])
def test_reject_before_snapshot(tmp_path, monkeypatch, kind):
    panel, _ = setup(tmp_path, host="0.0.0.0" if kind == "bind" else "127.0.0.1",
                     contained=kind != "legacy")
    auth = _auth(panel)
    def forbidden(*a, **kw):
        pytest.fail("denied export accessed adapter")
    monkeypatch.setattr(panel, "_restricted_adapter", forbidden)
    status = 400
    route, method, mime = ROUTE, "POST", "application/json"
    peer, payload = "127.0.0.1", json.dumps(CONFIRM)
    if kind == "missing": auth, status = {}, 401
    if kind == "wrong": auth["X-Elysia-Token"], status = "wrong", 401
    if kind == "peer": peer, status = "192.0.2.3", 403
    if kind == "bind": status = 403
    if kind == "host": auth["Host"], status = "example.invalid", 403
    if kind == "host-userinfo": auth["Host"], status = "example.invalid@localhost", 403
    if kind == "origin": auth["Origin"], status = "http://example.invalid", 403
    if kind == "fetch-site": auth["Sec-Fetch-Site"], status = "cross-site", 403
    if kind == "get": method, status = "GET", 405
    if kind == "query": route += "?destination=elsewhere"
    if kind == "duplicate": payload = '{"confirm":"download-current-facts","confirm":"download-current-facts"}'
    if kind == "extra": payload = json.dumps({**CONFIRM, "destination": "elsewhere"})
    if kind == "wrong-confirm": payload = '{"confirm":true}'
    if kind == "array": payload = '[]'
    if kind == "invalid": payload = '{'
    if kind == "nonfinite": payload = '{"confirm":NaN}'
    if kind == "oversize": payload += ' ' * 4097
    if kind == "mime": mime = "application/problem+json"
    if kind == "charset": mime = "application/json; charset=latin1"
    before = files(tmp_path)
    response = panel.app.test_client().open(route, method=method, headers=auth, data=payload,
        content_type=mime, environ_overrides={"REMOTE_ADDR": peer})
    assert_refusal(response, status)
    assert files(tmp_path) == before


@pytest.mark.parametrize("mime,expected", [
    ("application/json", 200),
    ("application/json; charset=utf-8", 200),
    ('APPLICATION/JSON; Charset="UTF-8"', 200),
    ("application/json \t;\tCHARSET=UTF-8 ", 200),
    ("application/json; charset=latin1; charset=utf-8", 400),
    ("application/json; charset=utf-8; charset=latin1", 400),
    ("application/json; charset=utf-8; CHARSET=UTF-8", 400),
    ("application/json; broken-parameter", 400),
    ("application/json; charset", 400),
    ("application/json;", 400),
    ("application/json; charset=utf-8;", 400),
    ("application/json; charset=utf-8; other=value", 400),
    ("application/json; charset =utf-8", 400),
    ('application/json; charset="utf-8', 400),
    ('application/json; charset="utf-8"junk', 400),
    ('application/json; charset="utf-8; charset=latin1"', 400),
    ("application/json, application/json", 400),
    ("application/json; charset=utf-8, application/json", 400),
    ("application/json; charset=utf8", 400),
    ("application/problem+json", 400),
    ("", 400),
])
def test_export_raw_content_type_admission(tmp_path, monkeypatch, mime, expected):
    panel, _ = setup(tmp_path)
    fact = save(panel)
    adapter = panel._restricted_adapter()
    calls = []

    def observed_adapter():
        calls.append(True)
        return adapter

    monkeypatch.setattr(panel, "_restricted_adapter", observed_adapter)
    before = files(tmp_path)
    response = panel.app.test_client().post(
        ROUTE, data=json.dumps(CONFIRM), content_type=mime, headers=_auth(panel))
    assert response.status_code == expected
    if expected == 200:
        assert calls == [True]
        assert response.headers["Content-Disposition"] == 'attachment; filename="elysia-current-facts.json"'
        assert response.headers["Cache-Control"] == "private, no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.json["facts"][0]["fact_id"] == fact
        assert response.json["facts"][0]["statement"] == OLD
    else:
        assert calls == []
        assert_refusal(response, 400)
    assert files(tmp_path) == before


@pytest.mark.parametrize("kind", ["duplicate", "skip", "previous", "wrong-category", "lost-markers", "malformed-id",
    "coerced-revision", "bad-tag", "bad-proposal", "duplicate-json", "nonfinite", "overflow",
    "corrupt", "missing", "size", "count"])
def test_corrupt_or_excessive_snapshot_fails_closed(tmp_path, monkeypatch, kind):
    from project_guardian import portable_facts
    panel, path = setup(tmp_path)
    fact = save(panel)
    correct(panel, fact, **{LINKS: [LABEL, PROPOSAL]})
    rows = json.loads(path.read_text())
    last = rows[-1]
    meta = last["metadata"]
    if kind == "duplicate": rows.append(copy.deepcopy(last))
    if kind == "skip": meta["revision"] = 3; last["thought"] = f"Restricted fact {fact} revision 3: {NEW}"
    if kind == "previous": meta["previous_statement"] = "Incorrect synthetic predecessor."
    if kind == "wrong-category": last["category"] = "other"
    if kind == "lost-markers": last["category"] = "other"; meta["kind"] = "other"
    if kind == "malformed-id": meta["fact_id"] = "not-a-fact"
    if kind == "coerced-revision": meta["revision"] = "2"
    if kind == "bad-tag": meta[LINKS][0]["approving_actor"] = "forged"
    if kind == "bad-proposal": meta[LINKS][1]["confidence"] = True
    raw = json.dumps(rows)
    if kind == "duplicate-json": raw = raw.replace('"revision": 2', '"revision": 1, "revision": 2', 1)
    if kind == "nonfinite": raw = raw.replace('"confidence": 1.0', '"confidence": NaN', 1)
    if kind == "overflow": raw = raw.replace('"confidence": 1.0', '"confidence": 1e999', 1)
    if kind == "corrupt": raw = "["
    if kind == "size": monkeypatch.setattr(portable_facts, "MAX_BYTES", 100)
    if kind == "count": monkeypatch.setattr(portable_facts, "MAX_FACTS", 0)
    if kind == "missing": path.unlink()
    else: path.write_text(raw)
    before = files(tmp_path)
    assert_refusal(export(panel), 503)
    assert files(tmp_path) == before


def test_empty_and_retained_prefix(tmp_path):
    panel, path = setup(tmp_path)
    response = export(panel)
    assert response.status_code == 200 and response.json["facts"] == []
    fact = save(panel)
    correct(panel, fact)
    rows = json.loads(path.read_text())
    path.write_text(json.dumps(rows[-1:]))
    panel, _ = setup(tmp_path)
    response = export(panel)
    assert response.status_code == 200
    assert [(r["fact_id"], r["revision"], r["statement"]) for r in response.json["facts"]] == [(fact, 2, NEW)]


def test_concurrent_correction_reads_detached_snapshot(tmp_path, monkeypatch):
    from project_guardian import portable_facts
    panel, _ = setup(tmp_path)
    fact = save(panel)
    entered, release = threading.Event(), threading.Event()
    original = portable_facts._check_history
    def pause(entries, rows):
        entered.set()
        assert release.wait(10)
        return original(entries, rows)
    monkeypatch.setattr(portable_facts, "_check_history", pause)
    responses = []
    thread = threading.Thread(target=lambda: responses.append(export(panel)))
    thread.start()
    try:
        assert entered.wait(10)
        correct(panel, fact)
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    assert responses[0].status_code == 200
    assert responses[0].json["facts"][0]["statement"] == OLD
    assert export(panel).json["facts"][0]["statement"] == NEW


def test_actual_rendered_download_handler(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable")
    panel, _ = setup(tmp_path)
    html = panel.app.test_client().get("/").text
    assert 'id="export-current-facts"' in html and 'private information' in html
    legacy, _ = setup(tmp_path, contained=False)
    assert 'id="export-current-facts"' not in legacy.app.test_client().get("/").text
    pieces = []
    for name in ("restrictedHeaders", "restrictedReady", "containedWorkflowFetch"):
        match = re.search(r"^        function " + name + r"\([^\n]*\) \{.*?^        \}", html, re.S | re.M)
        assert match
        pieces.append(match.group())
    match = re.search(r"^        window.downloadCurrentFacts = async function\(\) \{.*?^        \};", html, re.S | re.M)
    assert match
    pieces.append(match.group())
    harness = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
const button = {disabled:false}, status = {textContent:''};
let consent=false, requests=[], clicks=0, revokes=0, finish, reject;
const window={confirm:()=>consent};
const urls={createObjectURL:b=>{assert.equal(b.size,123);return 'blob:synthetic';},revokeObjectURL:u=>{assert.equal(u,'blob:synthetic');revokes++;}};
const document={getElementById:id=>id==='export-current-facts'?button:status,
createElement:tag=>{assert.equal(tag,'a');return {click(){assert.equal(this.href,'blob:synthetic');assert.equal(this.download,'elysia-current-facts.json');clicks++;}};}};
const context={window,document,URL:urls,setTimeout:fn=>fn(),CONTAINED_DASHBOARD:true,RESTRICTED_IDENTITY:'synthetic',RESTRICTED_TOKEN:'synthetic-token',
fetch:(url,opts)=>{requests.push([url,opts]);return new Promise((r,j)=>{finish=r;reject=j;});}};
vm.runInNewContext(fs.readFileSync(0,'utf8'),context);
const good={ok:true,redirected:false,headers:{get:n=>n==='Content-Disposition'?'attachment; filename="elysia-current-facts.json"':'application/json'},blob:async()=>({size:123})};
(async()=>{
 await window.downloadCurrentFacts();assert.equal(requests.length,0);
 consent=true;context.RESTRICTED_TOKEN='';await window.downloadCurrentFacts();assert.equal(requests.length,0);
 context.RESTRICTED_TOKEN='synthetic-token';let pending=window.downloadCurrentFacts();await window.downloadCurrentFacts();
 assert.equal(requests.length,1);assert.equal(button.disabled,true);
 const [url,opts]=requests[0]; assert.equal(url,'/api/memory/export-current-facts');assert.equal(opts.method,'POST');assert.equal(opts.redirect,'error');assert.equal(opts.mode,'same-origin');assert.equal(opts.cache,'no-store');
 assert.deepEqual(JSON.parse(opts.body),{confirm:'download-current-facts'});assert.equal(opts.headers['X-Elysia-Token'],'synthetic-token');
 finish(good);await pending;assert.equal(clicks,1);assert.equal(revokes,1);assert.equal(button.disabled,false);
 for(const bad of [{...good,ok:false},{...good,redirected:true},{...good,headers:{get:()=>null}},{...good,blob:async()=>{throw Error('private synthetic error');}},{...good,blob:async()=>({size:99999999})}]){
  pending=window.downloadCurrentFacts();finish(bad);await pending;assert.equal(clicks,1);assert.equal(button.disabled,false);assert(!status.textContent.includes('private synthetic error'));
 }
 pending=window.downloadCurrentFacts();reject(Error("private synthetic network error"));await pending;assert.equal(clicks,1);assert.equal(button.disabled,false);assert(!status.textContent.includes("private synthetic network error"));
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", harness], input="\n".join(pieces), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
