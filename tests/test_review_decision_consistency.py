"""Isolate actual dashboard handlers and EAI approval verifier, without server startup."""
import ast
import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from fastapi import Form, HTTPException
from fastapi.responses import JSONResponse
from project_guardian.approval_store import ApprovalStore
from project_guardian.review_queue import ReviewQueue

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def decision_system(tmp_path):
    queue = ReviewQueue(tmp_path / 'reviews.jsonl')
    store = ApprovalStore(tmp_path / 'approvals.json')
    context = {'source': 'eai_dry_run', 'action_type': 'read', 'target': 'synthetic',
               'metadata': {'scope': 'test'}, 'artifact_content': {'present': False}}
    request_id = queue.enqueue('eai_safety', 'read', context)
    ns = dict(Form=Form, HTTPException=HTTPException, JSONResponse=JSONResponse,
              review_queue=queue, approval_store=store)
    tree = ast.parse((ROOT / 'project_guardian/ui/app.py').read_text(encoding='utf-8'))
    names = {'approve_review', 'deny_review', '_record_review_decision'}
    routes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    for n in routes:
        n.decorator_list = []
    exec(compile(ast.Module(body=routes, type_ignores=[]), '<actual dashboard handlers>', 'exec'), ns)
    tree = ast.parse((ROOT / 'project_guardian/eai_safety.py').read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'EAISafetyFramework')
    wanted = {'_approval_reference_verified', '_approval_context_matches', '_approval_metadata', '_fingerprint'}
    cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    cls.decorator_list = []
    env = dict(Optional=Optional, Dict=Dict, Any=Any, logger=logging.getLogger(__name__))
    exec(compile(ast.Module(body=[cls], type_ignores=[]), '<actual EAI methods>', 'exec'), env)
    framework = env['EAISafetyFramework']()
    framework.review_queue, framework.approval_store = queue, store
    def verify(rid=request_id, target='synthetic'):
        return framework._approval_reference_verified(rid, 'read', target, {'scope': 'test'}, None)
    def decide(decision, rid=request_id):
        return asyncio.run(ns[decision + '_review'](rid, '', 'human'))
    return queue, store, context, request_id, verify, decide


@pytest.mark.parametrize('decision', ['approve', 'deny'])
@pytest.mark.parametrize('status', ['approved', 'denied'])
def test_terminal_rejected_before_store_write(decision_system, decision, status):
    q, s, c, rid, verify, decide = decision_system
    assert q.update_status(rid, status)
    before = q.queue_file.read_bytes()
    with pytest.raises(HTTPException) as exc:
        decide(decision)
    assert exc.value.status_code == 409
    assert s.get_approval(rid) is None
    assert q.queue_file.read_bytes() == before
    assert not verify()


@pytest.mark.parametrize('decision', ['approve', 'deny'])
@pytest.mark.parametrize('failure', ['false', 'exception', 'not_persisted'])
def test_failed_transition_never_publishes(decision_system, monkeypatch, decision, failure):
    q, s, c, rid, verify, decide = decision_system
    def fail(*args, **kwargs):
        if failure == 'exception':
            raise OSError('synthetic append error')
        return failure == 'not_persisted'
    monkeypatch.setattr(q, 'update_status', fail)
    with pytest.raises(HTTPException):
        decide(decision)
    assert s.get_approval(rid) is None
    assert not verify()


@pytest.mark.parametrize('decision', ['approve', 'deny'])
@pytest.mark.parametrize('failure', ['false', 'exception', 'not_persisted'])
def test_failed_store_not_reported_success(decision_system, monkeypatch, decision, failure):
    q, s, c, rid, verify, decide = decision_system
    def fail(*args, **kwargs):
        if failure == 'exception':
            raise OSError('synthetic store error')
        return failure == 'not_persisted'
    monkeypatch.setattr(s, decision, fail)
    with pytest.raises(HTTPException):
        decide(decision)
    assert q.get_request(rid).status == ('approved' if decision == 'approve' else 'denied')
    assert s.get_approval(rid) is None
    assert not verify()
    with pytest.raises(HTTPException):
        decide(decision)


@pytest.mark.parametrize('decision', ['approve', 'deny'])
def test_legitimate_decision_and_reopen(decision_system, decision):
    q, s, c, rid, verify, decide = decision_system
    assert decide(decision).status_code == 200
    status = 'approved' if decision == 'approve' else 'denied'
    assert ReviewQueue(q.queue_file).get_request(rid).status == status
    assert ApprovalStore(s.store_file).get_approval(rid).approved is (decision == 'approve')
    assert verify() is (decision == 'approve')
    assert not verify(target='different')
    with pytest.raises(HTTPException):
        decide(decision)


@pytest.mark.parametrize('state', ['pending', 'denied', 'fenced', 'unknown'])
def test_legacy_or_inconsistent_store_cannot_verify(decision_system, state):
    q, s, c, rid, verify, decide = decision_system
    if state == 'denied':
        assert q.update_status(rid, 'denied')
    if state == 'fenced':
        with q.queue_file.open('a') as f:
            f.write(json.dumps({'request_id': rid, 'status': 'denied'}) + '\n')
    if state == 'unknown':
        rid = 'missing'
    assert s.approve(rid, context=c)
    assert not verify(rid)
    before = s.store_file.read_bytes()
    with pytest.raises(HTTPException):
        decide('approve', rid)
    assert s.store_file.read_bytes() == before


def test_approved_queue_conflicting_context_and_store(decision_system):
    q, s, c, rid, verify, decide = decision_system
    assert q.update_status(rid, 'approved')
    assert s.approve(rid, context={'different': True})
    assert not verify()


def test_standalone_store_contract(decision_system):
    _, s, c, _, _, _ = decision_system
    assert s.approve('standalone', context=c)
    assert s.is_approved('standalone', context=c)
    assert not s.is_approved('standalone', context={})


def test_conflicting_terminal_history_is_fenced(decision_system):
    q, s, c, rid, verify, decide = decision_system
    assert q.update_status(rid, 'approved')
    assert s.approve(rid, context=c)
    row = q.get_request(rid).to_dict()
    row['status'] = 'denied'
    with q.queue_file.open('a') as f:
        f.write(json.dumps(row) + '\n')
    assert q.get_request(rid) is None
    assert not verify()


@pytest.mark.parametrize('invalid', ['false', 1, None])
def test_malformed_approval_flag_rejected(decision_system, invalid):
    q, s, c, rid, verify, decide = decision_system
    assert q.update_status(rid, 'approved')
    assert s.approve(rid, context=c)
    raw = json.loads(s.store_file.read_text())
    raw[rid]['approved'] = invalid
    s.store_file.write_text(json.dumps(raw))
    assert not verify()


@pytest.mark.parametrize('decision', ['approve', 'deny'])
def test_corrupt_approval_store_is_preserved(decision_system, decision):
    q, s, c, rid, verify, decide = decision_system
    before = b'{"broken":'
    s.store_file.write_bytes(before)
    with pytest.raises(HTTPException):
        decide(decision)
    assert s.store_file.read_bytes() == before
    assert not verify()


def test_changed_request_context_is_fenced(decision_system):
    q, s, c, rid, verify, decide = decision_system
    row = q.get_request(rid).to_dict()
    row['context'] = {'target': 'different'}
    with q.queue_file.open('a') as f:
        f.write(json.dumps(row) + '\n')
    assert q.get_request(rid) is None
    with pytest.raises(HTTPException):
        decide('approve')
    assert s.get_approval(rid) is None


def test_unknown_and_fenced_without_approval_cannot_publish(decision_system):
    q, s, c, rid, verify, decide = decision_system
    with q.queue_file.open('a') as f:
        f.write(json.dumps({'request_id': rid, 'status': 'denied'}) + '\n')
    for request_id in (rid, 'unknown'):
        with pytest.raises(HTTPException):
            decide('approve', request_id)
        assert s.get_approval(request_id) is None
        assert not verify(request_id)


def test_failed_route_publication_cannot_authorize_replay(decision_system, monkeypatch):
    q, s, c, rid, verify, decide = decision_system
    pending = q.get_request(rid).to_dict()
    original = s.approve
    def conflict(*args, **kwargs):
        result = original(*args, **kwargs)
        row = {**pending, 'status': 'denied'}
        with q.queue_file.open('a') as f:
            f.write(json.dumps(row) + '\n')
        return result
    monkeypatch.setattr(s, 'approve', conflict)
    with pytest.raises(HTTPException) as exc:
        decide('approve')
    assert exc.value.status_code == 500
    assert q.get_request(rid) is None
    assert s.is_approved(rid, context=c)  # Raw record exists, not replay authority.
    assert not s.is_queue_approved(rid, review_queue=q, context=c,
                                   component='eai_safety', action='read')
    assert not verify()
