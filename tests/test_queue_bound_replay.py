import json
import pytest
from project_guardian.approval_store import ApprovalStore
from project_guardian.review_queue import ReviewQueue

@pytest.fixture
def pair(tmp_path):
    q = ReviewQueue(tmp_path / 'queue.jsonl')
    s = ApprovalStore(tmp_path / 'store.json')
    c = {'target': 'synthetic', 'component': 'FileWriter', 'action': 'write'}
    rid = q.enqueue('FileWriter', 'write', c)
    return q, s, c, rid


def replay(q, s, c, rid, component='FileWriter', action='write'):
    return s.is_queue_approved(rid, review_queue=q, context=c, component=component, action=action)


@pytest.mark.parametrize('state', ['pending', 'denied', 'approved', 'fenced', 'missing', 'unreadable', 'no_queue', 'wrong_queue'])
def test_queue_bound_states(pair, tmp_path, monkeypatch, state):
    q, s, c, rid = pair
    if state in ('denied', 'approved', 'fenced'):
        assert q.update_status(rid, 'denied' if state == 'denied' else 'approved')
    assert s.approve(rid, context=c)
    if state == 'fenced':
        row = q.get_request(rid).to_dict()
        row['status'] = 'denied'
        with q.queue_file.open('a') as f:
            f.write(json.dumps(row) + '\n')
    elif state == 'missing':
        q.queue_file.unlink()
    elif state == 'unreadable':
        def fail(*args):
            raise PermissionError('synthetic read failure')
        monkeypatch.setattr(q, 'get_request', fail)
    elif state == 'no_queue':
        q = None
    elif state == 'wrong_queue':
        q = ReviewQueue(tmp_path / 'other.jsonl')
    assert replay(q, s, c, rid) is (state == 'approved')


def test_positive_after_reopen_and_identity_binding(pair):
    q, s, c, rid = pair
    assert q.update_status(rid, 'approved')
    assert s.approve(rid, context=c)
    q, s = ReviewQueue(q.queue_file), ApprovalStore(s.store_file)
    assert replay(q, s, c, rid)
    assert not replay(q, s, c, rid, component='WebReader')
    assert not replay(q, s, c, rid, action='read')
    assert not replay(q, s, {**c, 'target': 'other'}, rid)


@pytest.mark.parametrize('store_state', ['missing', 'denied', 'corrupt', 'wrong_context', 'wrong_id'])
def test_store_evidence_required(pair, store_state):
    q, s, c, rid = pair
    assert q.update_status(rid, 'approved')
    if store_state == 'denied':
        assert s.deny(rid)
    elif store_state == 'corrupt':
        s.store_file.write_text('{broken')
    elif store_state == 'wrong_context':
        assert s.approve(rid, context={'different': True})
    elif store_state == 'wrong_id':
        assert s.approve(rid, context=c)
        data = json.loads(s.store_file.read_text())
        data[rid]['request_id'] = 'different'
        s.store_file.write_text(json.dumps(data))
    assert not replay(q, s, c, rid)


def test_conflict_during_store_check_denies(pair, monkeypatch):
    q, s, c, rid = pair
    assert q.update_status(rid, 'approved')
    assert s.approve(rid, context=c)
    original = s.is_approved
    def conflict(*args, **kwargs):
        result = original(*args, **kwargs)
        row = q.get_request(rid).to_dict()
        row['status'] = 'denied'
        with q.queue_file.open('a') as f:
            f.write(json.dumps(row) + '\n')
        return result
    monkeypatch.setattr(s, 'is_approved', conflict)
    assert not replay(q, s, c, rid)


def test_standalone_record_is_not_queue_authority(pair):
    q, s, c, rid = pair
    assert s.approve('standalone', context=c)
    assert s.is_approved('standalone', context=c)
    assert not replay(q, s, c, 'standalone')


@pytest.mark.parametrize('module, index, component, action', [
    ('file_writer', 0, 'FileWriter', 'FILE_WRITE'),
    ('external', 0, 'WebReader', 'NETWORK_ACCESS'),
    ('external', 1, 'WebReader', 'NETWORK_ACCESS'),
    ('mutation', 0, 'MutationEngine', 'GOVERNANCE_MUTATION'),
    ('subprocess_runner', 0, 'SubprocessRunner', 'SUBPROCESS_EXECUTION'),
    ('subprocess_runner', 1, 'SubprocessRunner', 'SUBPROCESS_EXECUTION'),
])
@pytest.mark.parametrize('state', ['approved', 'pending', 'denied', 'fenced', 'missing', 'no_store', 'no_queue'])
def test_actual_gateway_replay_branch(tmp_path, module, index, component, action, state):
    # Exercise the actual gate branch in isolation, not the effect or full entry point.
    import ast
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import Mock
    path = Path(__file__).resolve().parents[1] / 'project_guardian' / (module + '.py')
    tree = ast.parse(path.read_text(encoding='utf-8'))
    blocks = []
    for node in ast.walk(tree):
        body = getattr(node, 'body', None)
        if isinstance(body, list):
            for i, stmt in enumerate(body[:-1]):
                if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                        and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == 'approved_replay'
                        and isinstance(stmt.value, ast.Constant) and stmt.value.value is False):
                    blocks.append((stmt.lineno, [stmt, body[i + 1]]))
    blocks.sort(key=lambda b: b[0])
    code = compile(ast.Module(body=blocks[index][1], type_ignores=[]), str(path), 'exec')
    q, s = ReviewQueue(tmp_path / 'q.jsonl'), ApprovalStore(tmp_path / 's.json')
    c = {'component': component, 'action': action, 'target': 'synthetic'}
    rid = q.enqueue(component, action, c)
    if state in ('approved', 'denied', 'fenced'):
        assert q.update_status(rid, 'denied' if state == 'denied' else 'approved')
    assert s.approve(rid, context=c)
    if state == 'fenced':
        row = q.get_request(rid).to_dict()
        row['status'] = 'denied'
        with q.queue_file.open('a') as f:
            f.write(json.dumps(row) + '\n')
    if state == 'missing':
        q.queue_file.unlink()
    class Rejected(Exception):
        def __init__(self, **kwargs):
            self.reason = kwargs['reason']
    memory = Mock()
    env = dict(self=SimpleNamespace(review_queue=None if state == 'no_queue' else q,
                                    approval_store=None if state == 'no_store' else s,
                                    memory=memory),
               request_id=rid, gate_context=c, TrustDeniedError=Rejected,
               MutationDeniedError=Rejected, file_path='synthetic', filename='synthetic',
               domain='synthetic', host='synthetic', method='GET', command=['synthetic'])
    env[action] = action
    if state == 'approved':
        exec(code, env)
        assert env['approved_replay'] is True
        memory.remember.assert_called_once()
    else:
        with pytest.raises(Rejected) as exc:
            exec(code, env)
        assert exc.value.reason == 'APPROVAL_NOT_FOUND_OR_CONTEXT_MISMATCH'
        assert env['approved_replay'] is False
        memory.remember.assert_not_called()
