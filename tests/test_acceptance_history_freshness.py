"""Run actual acceptance endpoint and history helpers with a synthetic producer."""
import ast
import hashlib
import shutil
import json
import os
import subprocess
import threading
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient


@pytest.fixture
def endpoint(tmp_path):
    source = Path(__file__).resolve().parents[1] / 'project_guardian/ui/app.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    names = {'_ensure_dir', '_prune_history_dir', '_acceptance_snapshot',
             '_acceptance_fresh', '_acceptance_log_evidence', '_archive_acceptance', 'run_acceptance'}
    nodes = [n for n in tree.body if (
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
    ) or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and
        t.id == '_acceptance_run_lock' for t in n.targets))]
    app = FastAPI()
    reports = tmp_path / 'REPORTS'
    reports.mkdir()
    script = tmp_path / 'scripts' / 'acceptance.ps1'
    script.parent.mkdir()
    script.write_text('# synthetic; never executed')
    runner = SimpleNamespace(TimeoutExpired=subprocess.TimeoutExpired)
    env = dict(app=app, project_root=tmp_path, subprocess=runner, os=os,
               json=json, hashlib=hashlib, datetime=datetime, threading=threading, uuid=uuid,
               Path=Path, Optional=Optional, HTTPException=HTTPException,
               JSONResponse=JSONResponse, MAX_LOG_BYTES=1000000,
               MAX_ACCEPTANCE_HISTORY=200, MAX_HISTORY_DAYS=30)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), env)
    ep = SimpleNamespace(reports=reports, script=script, env=env, active=None, ids=[],
        artifact=reports/'acceptance_last.json', log=reports/'acceptance_last.log',
        history=reports/'acceptance_history')
    def run(exit_code=0, produce=lambda: None):
        def fake(*args, **kwargs):
            command = args[0]
            assert command[:5] == ['powershell', '-ExecutionPolicy', 'Bypass', '-File', str(script.resolve())]
            assert kwargs['cwd'] == str(tmp_path)
            if len(command) == 7:
                assert command[5] == '-InvocationId'
                invocation_id = command[6]
                assert len(invocation_id) == 32 and uuid.UUID(hex=invocation_id).hex == invocation_id
                ep.ids.append(invocation_id)
                ep.active = reports/'acceptance_runs'/invocation_id
                assert ep.active.is_dir() and not list(ep.active.iterdir())
            try:
                produce()
            finally:
                ep.active = None
            return SimpleNamespace(returncode=exit_code, stdout='token=fictional', stderr='password=fictional')
        runner.run = fake
        with TestClient(app) as client:
            return client.post('/control/run-acceptance')
    ep.run = run
    return ep


def write_result(ep, status='pass', code=0, note='new', bom=False, log_content=b'current log', wrong_id=None):
    data = dict(status=status, exit_code=code, note=note)
    if ep.active is not None:
        data['invocation_id'] = wrong_id or ep.active.name
        data['log_sha256'] = hashlib.sha256(log_content or b'').hexdigest()
        target = ep.active/'acceptance.json'
        if log_content is not None:
            (ep.active/'acceptance.log').write_bytes(log_content)
    else:
        target = ep.artifact
    target.write_text(json.dumps(data), encoding='utf-8-sig' if bom else 'utf-8')


def history(ep):
    return list(ep.history.glob('*.json'))


def test_failed_invocation_does_not_archive_old_success(endpoint):
    ep = endpoint
    write_result(ep, note='previous')
    prior = ep.artifact.read_bytes()
    response = ep.run(3)
    assert response.json()['exit_code'] == 3
    assert response.json()['success'] is False
    assert ep.artifact.read_bytes() == prior
    assert history(ep) == []


def test_unchanged_successful_retry_not_evidence(endpoint):
    ep = endpoint
    write_result(ep)
    prior = ep.artifact.read_bytes()
    ep.log.write_text('old log')
    response = ep.run(0, lambda: ep.artifact.write_bytes(prior))
    assert response.json()['success'] is False
    assert response.json()['process_success'] is True
    assert response.json()['history_status'] == 'no_fresh_artifact'
    assert history(ep) == []


def test_fresh_json_stale_log_omitted(endpoint):
    ep = endpoint
    ep.log.write_text('old log')
    response = ep.run(0, lambda: write_result(ep, log_content=None))
    assert response.json()['success'] is False
    assert response.json()['history_status'] == 'missing_log'
    assert history(ep) == []
    assert ep.log.read_text() == 'old log'


def test_log_only_not_evidence(endpoint):
    ep = endpoint
    write_result(ep, note='old')
    response = ep.run(0, lambda: ep.log.write_text('new log'))
    assert response.json()['success'] is False
    assert history(ep) == []


@pytest.mark.parametrize('code,status,artifact_code', [(3,'pass',0),(0,'fail',1),(3,'fail',2),(0,'pass',False)])
def test_exit_mismatch_not_archived(endpoint, code, status, artifact_code):
    ep = endpoint
    response = ep.run(code, lambda: write_result(ep,status,artifact_code))
    assert response.json()['success'] is False
    assert response.json()['history_status'] == 'inconsistent_artifact'
    assert history(ep) == []


@pytest.mark.parametrize('code,status', [(0,'pass'),(3,'fail')])
def test_fresh_pair_redaction_and_bom(endpoint, code, status):
    ep = endpoint
    def produce():
        write_result(ep,status,code,bom=True,log_content='token=fictional\ncurrent log'.encode('utf-8-sig'))
    response = ep.run(code, produce)
    assert response.status_code == 200  # preserve canonical completed-process HTTP contract
    data = response.json()
    assert data['success'] is (code == 0)
    assert data['history_status'] == 'archived'
    assert 'fictional' not in data['stdout'] + data['stderr']
    [artifact] = history(ep)
    assert json.loads(artifact.read_text())['log_copied'] is True
    log = artifact.with_suffix('.log').read_text()
    assert 'current log' in log and 'fictional' not in log
    assert not list((ep.reports/'acceptance_runs').iterdir())
    assert not list(ep.history.glob('*.tmp'))


def test_same_second_entries_do_not_overwrite(endpoint):
    ep = endpoint
    for note in ('one','two'):
        assert ep.run(0, lambda: write_result(ep,note=note)).json()['success']
    assert {json.loads(p.read_text())['note'] for p in history(ep)} == {'one','two'}


def test_large_log_kept_out_of_archive(endpoint):
    ep = endpoint
    ep.env['MAX_LOG_BYTES'] = 512
    def produce():
        write_result(ep, log_content=b'x'*513)
    assert ep.run(0,produce).json()['success']
    [artifact] = history(ep)
    data = json.loads(artifact.read_text())
    assert data['log_too_large'] is True and data['log_copied'] is False
    assert data['log_size_bytes'] == 513
    assert not artifact.with_suffix('.log').exists()


def test_archive_failure_does_not_claim_success(endpoint, monkeypatch):
    ep = endpoint
    original = os.replace
    def fail_json(src, dst):
        if Path(dst).suffix == '.json':
            raise OSError('synthetic replace error')
        return original(src,dst)
    monkeypatch.setattr(os,'replace',fail_json)
    write_result(ep,note='old')
    ep.log.write_text('old log')
    def produce():
        write_result(ep, log_content=b'new log')
    response = ep.run(0,produce)
    assert response.json()['success'] is False
    assert response.json()['history_status'] == 'archive_error'
    assert list(ep.history.iterdir()) == []
    assert ep.artifact.exists() and ep.log.exists()


def test_missing_script(endpoint):
    endpoint.script.unlink()
    assert endpoint.run().status_code == 404


def test_timeout_preserves_prior_evidence_and_releases_lock(endpoint):
    ep = endpoint
    write_result(ep,note='old')
    def timeout():
        raise subprocess.TimeoutExpired('synthetic',300)
    assert ep.run(0,timeout).json()['status'] == 'timeout'
    assert history(ep) == []
    assert ep.run(0,lambda: write_result(ep)).json()['success']


def test_overlapping_handler_rejected(endpoint):
    ep = endpoint
    lock = ep.env['_acceptance_run_lock']
    with lock:
        assert ep.run().status_code == 409
    assert history(ep) == []


def test_retention_still_runs_for_archived_entries(endpoint):
    ep = endpoint
    ep.env['MAX_ACCEPTANCE_HISTORY'] = 2
    ep.history.mkdir()
    for i in range(3):
        path = ep.history / f'old{i}.json'
        path.write_text('{}')
        os.utime(path, (1,1))
    unrelated = ep.history / 'keep.txt'
    unrelated.write_text('keep')
    assert ep.run(0,lambda: write_result(ep)).json()['success']
    assert len(history(ep)) == 1 and unrelated.exists()



def test_unrelated_shared_writer_cannot_supply_evidence(endpoint):
    ep = endpoint
    def unrelated():
        ep.artifact.write_text(json.dumps(dict(status='pass', exit_code=0, note='unrelated')))
        ep.log.write_text('unrelated log')
    result = ep.run(0, unrelated).json()
    assert result['success'] is False
    assert history(ep) == []
    assert json.loads(ep.artifact.read_text())['note'] == 'unrelated'
    assert ep.log.read_text() == 'unrelated log'


def test_wrong_id_and_log_digest_rejected(endpoint):
    ep = endpoint
    assert ep.run(0, lambda: write_result(ep, wrong_id='f'*32)).json()['history_status'] == 'inconsistent_artifact'
    def mismatched():
        write_result(ep)
        (ep.active/'acceptance.log').write_bytes(b'unrelated')
    assert ep.run(0, mismatched).json()['history_status'] == 'inconsistent_artifact'
    assert history(ep) == []


def test_two_identical_runs_own_distinct_correlated_pairs(endpoint):
    ep = endpoint
    for _ in range(2):
        assert ep.run(0, lambda: write_result(ep)).json()['success'] is True
    assert len(set(ep.ids)) == 2
    assert {json.loads(p.read_text())['invocation_id'] for p in history(ep)} == set(ep.ids)
    assert all(p.with_suffix('.log').exists() for p in history(ep))


def test_own_log_only_and_other_run_not_removed(endpoint):
    ep = endpoint
    other = ep.reports/'acceptance_runs'/('f'*32)
    other.mkdir(parents=True)
    (other/'acceptance.json').write_text('other evidence')
    def log_only():
        (ep.active/'acceptance.log').write_bytes(b'partial')
        (ep.active/'unrelated.txt').write_text('preserve')
    assert ep.run(0, log_only).json()['success'] is False
    assert history(ep) == []
    assert (other/'acceptance.json').read_text() == 'other evidence'
    assert (ep.reports/'acceptance_runs'/ep.ids[-1]/'unrelated.txt').read_text() == 'preserve'


def test_dashboard_displays_evidence_status():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable for actual dashboard function execution')
    source = (Path(__file__).resolve().parents[1]/'project_guardian/ui/templates/dashboard.html').read_text()
    function = source[source.index('async function runAcceptance()'):source.index('async function setTask(')]
    for payload, expected in [({'success': False, 'exit_code': 0, 'history_status': 'no_fresh_artifact'}, 'NOT VERIFIED'),
                              ({'success': True, 'exit_code': 0, 'history_status': 'archived'}, 'PASS'),
                              ({'success': False, 'exit_code': 3, 'history_status': 'archived'}, 'FAIL')]:
        js = "const elements={}; const document={getElementById:(id)=>elements[id]??=( {style:{}} )};" + function
        js += "\nconst fetch=async()=>({json:async()=>(" + json.dumps(payload) + ")});runAcceptance().then(()=>console.log(elements['output-content'].textContent));"
        result = subprocess.run([node, '-e', js], capture_output=True, text=True, check=True)
        assert expected in result.stdout and payload['history_status'] in result.stdout


@pytest.mark.parametrize('code', [0, 1])
def test_producer_artifact_logic_without_acceptance_workload(tmp_path, code):
    shell = shutil.which('pwsh') or shutil.which('powershell')
    if not shell:
        pytest.skip('PowerShell unavailable for actual producer artifact execution')
    producer = (Path(__file__).resolve().parents[1]/'scripts/acceptance.ps1').read_text(encoding='utf-8')
    setup = producer[:producer.index('# Start time for duration calculation')]
    tail = producer[producer.index('# Write acceptance artifacts'):]
    script = tmp_path/'scripts'/'acceptance.ps1'
    script.parent.mkdir()
    script.write_text(setup + f"\n$startTime = Get-Date\n$finalExitCode = {code}\n$pytestExitCode = {code}\n$invariantExitCode = 0\n$checksRun = @('synthetic')\n$checksSkipped = @()\n$pytestOutput = 'token=fictional'\n" + tail, encoding='utf-8')
    reports = tmp_path/'REPORTS'
    def invoke(*args):
        return subprocess.run([shell, '-NoProfile', '-File', str(script), *args], capture_output=True, timeout=30)
    for invocation in ('a'*32, 'b'*32):
        run_dir = reports/'acceptance_runs'/invocation
        run_dir.mkdir(parents=True)
        assert invoke('-InvocationId', invocation).returncode == code
        data = json.loads((run_dir/'acceptance.json').read_text(encoding='utf-8-sig'))
        log = (run_dir/'acceptance.log').read_bytes()
        assert data['invocation_id'] == invocation and data['exit_code'] == code
        assert data['log_sha256'] == hashlib.sha256(log).hexdigest()
        assert 'fictional' not in log.decode('utf-8-sig')
        assert (reports/'acceptance_last.json').read_bytes() == (run_dir/'acceptance.json').read_bytes()
        assert (reports/'acceptance_last.log').read_bytes() == log
        assert invoke('-InvocationId', invocation).returncode != 0  # Cannot reuse a completed pair.
    assert invoke('-InvocationId', '../wrong').returncode != 0
    assert invoke('-InvocationId', 'c'*32).returncode != 0  # Missing reserved directory.
    assert invoke().returncode == code
    legacy = json.loads((reports/'acceptance_last.json').read_text(encoding='utf-8-sig'))
    assert 'invocation_id' not in legacy and 'log_sha256' not in legacy
    assert legacy['exit_code'] == code and (reports/'acceptance_last.log').exists()
