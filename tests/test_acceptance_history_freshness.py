"""Run actual acceptance endpoint and history helpers with a synthetic producer."""
import ast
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
             '_acceptance_fresh', '_archive_acceptance', 'run_acceptance'}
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
               json=json, datetime=datetime, threading=threading, uuid=uuid,
               Path=Path, Optional=Optional, HTTPException=HTTPException,
               JSONResponse=JSONResponse, MAX_LOG_BYTES=1000000,
               MAX_ACCEPTANCE_HISTORY=200, MAX_HISTORY_DAYS=30)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), env)
    def run(exit_code=0, produce=lambda: None):
        def fake(*args, **kwargs):
            assert args[0][-1] == str(script.resolve())
            assert kwargs['cwd'] == str(tmp_path)
            produce()
            return SimpleNamespace(returncode=exit_code, stdout='token=fictional', stderr='password=fictional')
        runner.run = fake
        with TestClient(app) as client:
            return client.post('/control/run-acceptance')
    return SimpleNamespace(reports=reports, script=script, run=run, env=env,
        artifact=reports/'acceptance_last.json', log=reports/'acceptance_last.log',
        history=reports/'acceptance_history')


def write_result(ep, status='pass', code=0, note='new', bom=False):
    ep.artifact.write_text(json.dumps(dict(status=status, exit_code=code, note=note)),
                           encoding='utf-8-sig' if bom else 'utf-8')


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
    response = ep.run(0, lambda: write_result(ep))
    assert response.json()['success'] is True
    [artifact] = history(ep)
    data = json.loads(artifact.read_text())
    assert data['log_copied'] is False
    assert not artifact.with_suffix('.log').exists()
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
        write_result(ep,status,code,bom=True)
        ep.log.write_text('token=fictional\ncurrent log', encoding='utf-8-sig')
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
    assert 'fictional' in ep.log.read_text(encoding='utf-8-sig')
    assert not list(ep.history.glob('*.tmp'))


def test_same_second_entries_do_not_overwrite(endpoint):
    ep = endpoint
    for note in ('one','two'):
        assert ep.run(0, lambda: write_result(ep,note=note)).json()['success']
    assert {json.loads(p.read_text())['note'] for p in history(ep)} == {'one','two'}


def test_large_log_kept_out_of_archive(endpoint):
    ep = endpoint
    ep.env['MAX_LOG_BYTES'] = 256
    def produce():
        write_result(ep)
        ep.log.write_bytes(b'x'*257)
    assert ep.run(0,produce).json()['success']
    [artifact] = history(ep)
    data = json.loads(artifact.read_text())
    assert data['log_too_large'] is True and data['log_copied'] is False
    assert data['log_size_bytes'] == 257
    assert not artifact.with_suffix('.log').exists()


def test_archive_failure_does_not_claim_success(endpoint, monkeypatch):
    ep = endpoint
    original = os.replace
    def fail_json(src, dst):
        if Path(dst).suffix == '.json':
            raise OSError('synthetic replace error')
        return original(src,dst)
    monkeypatch.setattr(os,'replace',fail_json)
    def produce():
        write_result(ep)
        ep.log.write_text('new log')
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
