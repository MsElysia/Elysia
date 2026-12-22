"""Manual-only method checks through the real contained dashboard."""
import json
import re
import subprocess

import pytest
from test_control_panel_restricted_runtime import _auth, _memory, _panel
from project_guardian import cooperation, local_checks

PATH = '/api/composition/check-inclusion'
BODY = dict(method='exclude_once', packet=None, included=None,
            total='320', component='10', rate='20')


@pytest.fixture
def local(tmp_path, monkeypatch):
    panel = _panel(_memory(tmp_path / 'memory.json'),
                   config={'contained_startup': True, 'disposable_root': str(tmp_path)})
    def forbidden(*a, **kw):
        pytest.fail('manual route accessed private state or network')
    for name in ('_restricted_adapter', '_conversation_store', '_runtime_memory_core'):
        monkeypatch.setattr(panel, name, forbidden)
    monkeypatch.setattr('socket.socket.connect', forbidden)
    return panel, panel.app.test_client(), _auth(panel)


def test_manual_route_and_fixed_share(local):
    _, client, headers = local
    response = client.post(PATH, headers=headers, json=BODY)
    assert response.status_code == 200, response.text
    assert 'no-store' in response.headers['Cache-Control']
    data = response.json
    assert data['amount_usd'] is None and data['status'] == 'needs_input'
    assert [r['amount_usd'] for r in data['scenarios']] == ['6200.00', '6400.00']
    for packet in (data['packet'], '{"included":"subtract","separate":"keep","unknown":"ask"}'):
        checked = client.post(PATH, headers=headers, json={**BODY, 'packet': packet,
                              'total': '1234567', 'component': '2', 'rate': '1', 'included': True})
        assert checked.status_code == 200
        assert checked.json['amount_usd'] == '1234565.00'
        assert checked.json['packet'] == data['packet']
        assert checked.json['review']['frontier_prompt'] == data['review']['frontier_prompt']


@pytest.mark.parametrize('fields', [
    {'reviewed': {}}, {'conversation_id': 'PRIVATE'}, {'included': 1},
    {'total': '1e2'}, {'rate': 'NaN'}, {'component': 1}, {'component': '321'},
    {'packet': '{"included":"subtract","separate":"keep","unknown":"PRIVATE"}'},
    {'packet': cooperation.export_method('include_once')}, {'method': 'PRIVATE'},
    {'packet': 'x'*513}, {'rate': '1.001'}, {'total': '1', 'component': '2'},
])
def test_refusal(local, fields):
    _, client, headers = local
    response = client.post(PATH, headers=headers, json={**BODY, **fields})
    assert response.status_code == 400
    assert 'PRIVATE' not in response.text and 'amount_usd' not in response.json
    assert 'no-store' in response.headers['Cache-Control']


@pytest.mark.parametrize('raw,mime', [
    ('[]', 'application/json'), ('null', 'application/json'),
    ('{"method": NaN}', 'application/json'),
    ('{"method":"include_once",'+json.dumps(BODY)[1:], 'application/json'),
    (json.dumps(BODY), 'application/json; charset=utf-8; charset=utf-8'),
    (json.dumps(BODY), 'application/other+json'),
    (' '*4096+json.dumps(BODY), 'application/json'),
    ('{', 'application/json'),
])
def test_raw_admission(local, raw, mime, monkeypatch):
    _, client, headers = local
    def forbidden(*a, **kw):
        pytest.fail('malformed input reached calculation')
    # Schema validation stays inside check_total; only computation is forbidden.
    monkeypatch.setattr(local_checks.composition, 'evaluate_inclusion', forbidden)
    assert client.post(PATH, headers=headers, data=raw, content_type=mime).status_code == 400


@pytest.mark.parametrize('headers_extra,peer,expected', [
    ({'X-Elysia-Token':'bad'}, '127.0.0.1', 401),
    ({'Host':'example.invalid'}, '127.0.0.1', 403),
    ({'Origin':'http://example.invalid'}, '127.0.0.1', 403),
    ({'Sec-Fetch-Site':'cross-site'}, '127.0.0.1', 403),
    ({}, '192.0.2.1', 403),
])
def test_denials_before_calculation(local, monkeypatch, headers_extra, peer, expected):
    _, client, headers = local
    def forbidden(*a, **kw):
        pytest.fail('denied request reached method')
    monkeypatch.setattr(local_checks, 'check_total', forbidden)
    response = client.post(PATH, headers={**headers, **headers_extra}, json=BODY,
                           environ_overrides={'REMOTE_ADDR':peer})
    assert response.status_code == expected
    assert 'no-store' in response.headers['Cache-Control']


def test_legacy_and_rendered_js(tmp_path):
    panel = _panel(_memory(tmp_path/'legacy.json'))
    assert panel.app.test_client().post(PATH, headers=_auth(panel), json=BODY).status_code == 400
    assert 'id="inclusion-check"' not in panel.app.test_client().get('/').text
    panel = _panel(_memory(tmp_path/'contained.json'), config={'contained_startup': True,
                   'disposable_root':str(tmp_path)})
    html = panel.app.test_client().get('/').text
    assert 'id="inclusion-check"' in html
    script = re.search(r'<script>(.*?)</script>', html, re.S).group(1)
    subprocess.run(['node','--check'],input=script,text=True,check=True)
    start = script.index('window.clearLocalTotal =')
    end = script.index('window.lookupSavedFacts =', start)
    js = script[start:end]
    good = local_checks.check_total(BODY)
    harness = r"""
const assert = require('node:assert/strict');
const window = globalThis, fields = {};
const document = {getElementById: id => fields[id] ||= {value:'',hidden:false,textContent:''}};
const CONTAINED_DASHBOARD = true, restrictedReady = () => true;
const field = name => document.getElementById('inclusion-'+name);
const pending = [];
function containedWorkflowFetch(url, options) {
  assert.equal(url,'/api/composition/check-inclusion');
  assert.equal(options.redirect,'error'); assert.equal(options.cache,'no-store');
  pending.push({options});
  return new Promise(resolve => pending.at(-1).finish = data => resolve({ok:true,json:async()=>data}));
}
""" + js + "\nconst good = "+json.dumps(good)+r""";
(async () => {
 field('method').value='exclude_once';field('total').value='320';field('component').value='10';field('rate').value='20';
 let a=checkLocalTotal(); clearLocalTotal(); pending[0].finish(good);await a;
 assert.equal(field('result').textContent,''); assert.equal(field('public').hidden,true);
 a=checkLocalTotal(); field('total').value='321';clearLocalTotal();pending[1].finish(good);await a;
 assert.equal(field('share').value,'');
 field('total').value='320';a=checkLocalTotal();let b=checkLocalTotal();
 pending[3].finish(good);await b;pending[2].finish({});await a;
 assert.match(field('result').textContent,/Does the current total/);
 assert.equal(field('share').value,good.packet);
 a=checkLocalTotal();pending[4].finish({...good,scenarios:[]});await a;
 assert.match(field('result').textContent,/No subtotal/);assert.equal(field('public').hidden,true);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run(['node','-'],input=harness,text=True,check=True)
