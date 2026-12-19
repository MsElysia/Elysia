"""Independent ASTRA60 probes using real stored document-to-summary execution."""
from __future__ import annotations

import copy
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if 'project_guardian' not in sys.modules:
    package = types.ModuleType('project_guardian')
    package.__path__ = [str(ROOT / 'project_guardian')]
    package.__package__ = 'project_guardian'
    sys.modules['project_guardian'] = package

from project_guardian.conversation_continuity import ConversationStore, ContinuityError, resolve_conversation_root
from project_guardian.local_documents_search import folder_fingerprint
from project_guardian.composition_outcome_feedback import OutcomeFeedbackStore, OutcomeFeedbackError, resolve_outcome_feedback_root, build_strategy_context


class Model:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def generate(self, messages, *, json_mode=False):
        self.calls += 1
        response = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        if isinstance(response, Exception):
            raise response
        return response


def prepare(tmp_path, phrase='observer notes: confirmed'):
    documents = tmp_path / 'sources'
    documents.mkdir()
    (documents / 'observatory.md').write_text('Comet station opens at 19:30 UTC. Visitor orientation lasts 20 minutes.\n', encoding='utf-8')
    root = resolve_conversation_root(tmp_path)
    store = ConversationStore(root)
    conversation = store.create(objective='Prepare an observatory visit briefing', completion_condition='Preserve the source opening time in a working draft')
    cid = conversation['conversation_id']
    state = store.commit_operator_task_state(cid, expected_revision=0, outstanding_steps=['Find the opening notes', 'Draft the visit briefing'], next_safe_action='Find the opening notes')['conversation']
    first, second = [s['step_id'] for s in state['task_steps']]
    state = store.bind_operator_step(cid, step_id=first, expected_revision=state['checkpoint_revision'], capability='local.documents.search', arguments={'query':'Comet station', 'min_matches':1, 'required_substring':'19:30 UTC', 'expected_relative_path':'observatory.md', 'folder_label':documents.name, 'folder_fingerprint':folder_fingerprint(str(documents))})['conversation']
    state = store.execute_verified_bound_step(cid, step_id=first, expected_revision=state['checkpoint_revision'], authorize_record_completion=True, authorize_documents_search=True, documents_folder=str(documents))['conversation']
    state = store.bind_operator_step(cid, step_id=second, expected_revision=state['checkpoint_revision'], capability='compose.synthesize', arguments={'evidence_step_ids':[first], 'required_phrases':[phrase], 'banner':'WORKING DRAFT'})['conversation']
    return store, cid, first, second, state


def execute(store, cid, step, state, model, execution_id):
    return store.execute_verified_bound_step(cid, step_id=step, expected_revision=state['checkpoint_revision'], authorize_record_completion=True, authorize_compose_synthesize=True, draft_model=model, execution_id=execution_id)


def test_failed_task_is_visible_to_model_after_restart_without_rollover(tmp_path):
    store, cid, first, second, state = prepare(tmp_path)
    with pytest.raises(ContinuityError):
        execute(store, cid, second, state, Model('{"draft":"invalid"}'), 'exec_000000000000f001')
    reopened = ConversationStore(resolve_conversation_root(tmp_path))
    snapshot = reopened.get(cid)
    paths = [reopened._conv_path(cid), reopened._checkpoint_path(cid)]
    before_bytes = {str(p):p.read_bytes() for p in paths}
    context = reopened.assemble_model_context(cid, 'Continue my briefing', budget_tokens=20000)
    assert context['rolled_over'] is False
    assert context['objective'] == state['objective']
    projected = next(s for s in context['checkpoint']['task_steps'] if s['step_id'] == second)
    assert projected['execution_status'] == 'failed'
    assert projected['verification_status'] == 'failed'
    assert projected['last_failure_category'] == 'incorrect_result'
    assert context['checkpoint']['authorization_state'] == 'none'
    assert snapshot['checkpoint_revision'] == state['checkpoint_revision']
    assert snapshot['task_steps'][0] == state['task_steps'][0]
    assert before_bytes == {str(p):p.read_bytes() for p in paths}


def test_failed_attempt_replay_does_not_execute_or_conflict_with_feedback(tmp_path):
    store, cid, first, second, state = prepare(tmp_path)
    execution_id = 'exec_000000000000f002'
    with pytest.raises(ContinuityError):
        execute(store, cid, second, state, Model('{"draft":"invalid"}'), execution_id)
    store = ConversationStore(resolve_conversation_root(tmp_path))
    before = copy.deepcopy(store.get(cid))
    entries = copy.deepcopy(store.outcome_store.export_store()['entries'])
    good = Model(json.dumps({'draft':'WORKING DRAFT\nComet station opens at 19:30 UTC. observer notes: confirmed'}))
    with pytest.raises(ContinuityError):
        execute(store, cid, second, state, good, execution_id)
    assert good.calls == 0
    assert store.get(cid) == before
    assert store.outcome_store.export_store()['entries'] == entries
    done = execute(store, cid, second, state, good, 'exec_000000000000f003')
    assert good.calls == 1
    assert done['verified'] is True
    assert done['conversation']['task_steps'][0] == state['task_steps'][0]
    receipts = [e for e in store.outcome_store.export_store()['entries'] if e['capability']=='compose.synthesize']
    assert len(receipts) == 2
    assert {e['success'] for e in receipts} == {True, False}


@pytest.mark.parametrize('generation', [
    {'source':'local_model','model_attempts':True,'model_failures':[]},
    {'source':'local_model','model_attempts':2,'model_failures':[]},
    {'source':'local_model','model_attempts':1,'model_failures':['output_rejected']},
    {'source':'host_fallback','model_attempts':2,'model_failures':[]},
    {'source':'host_fallback','model_attempts':1,'model_failures':['output_rejected']},
    {'source':'unknown','model_attempts':1,'model_failures':[]},
    {'source':'local_model','model_attempts':1,'model_failures':{},'text':'private'},
    {'source':[],'model_attempts':1,'model_failures':[]},
    {'source':'local_model','model_attempts':2,'model_failures':[{}]},
    {'source':'local_model','model_attempts':2,'model_failures':[[]]},
])
def test_inconsistent_or_unbounded_generation_metadata_cannot_supply_credit(tmp_path, generation):
    store = OutcomeFeedbackStore(resolve_outcome_feedback_root(tmp_path))
    receipt={'execution_id':'exec_000000000000f004','capability':'compose.synthesize','verified':True,'outcome':{'success':True},'generation':generation}
    with pytest.raises(OutcomeFeedbackError):
        store.ingest_receipt(receipt)
    assert store.export_store()['entry_count']==0


def test_bad_persisted_provenance_is_excluded_without_crashing_or_rewriting(tmp_path):
    store = OutcomeFeedbackStore(resolve_outcome_feedback_root(tmp_path))
    payload = json.loads(store.path.read_text())
    payload['entries'] = [
        {'entry_id':'bad-entry', 'receipt_id':'exec_000000000000f005',
         'capability':'compose.synthesize', 'success':True,
         'counts_toward_reliability':True, 'provenance':'host_verified_receipt',
         'generation':{'source':'local_model','model_attempts':2,'model_failures':[{}]}}
    ]
    store.path.write_text(json.dumps(payload))
    before = store.path.read_bytes()
    stats = store.stats_for('compose.synthesize')
    assert stats['sample_size'] == 0
    assert stats['unattributed_success_count'] == 1
    assert store.path.read_bytes() == before


def test_recovered_outputs_do_not_hide_model_failures_in_measured_history(tmp_path):
    store = OutcomeFeedbackStore(resolve_outcome_feedback_root(tmp_path), min_attempts=10, min_task_instances=3)
    explicit={'task_class':'research_briefing','required_output_type':'grounded_summary','input_structure':'free_text','verification_mode':'grounded_amounts'}
    for i in range(30):
        model_success=i<10
        receipt={'execution_id':f'exec_{i+0xf100:016x}','capability':'compose.synthesize','verified':True,'outcome':{'success':True},'generation':{'source':'local_model' if model_success else 'host_fallback','model_attempts':1 if model_success else 2,'model_failures':[] if model_success else ['output_rejected','output_rejected']}}
        store.ingest_receipt(receipt, conversation_id=f'conv_{i+0xf100:016x}', evaluation={'met':True}, strategy_context=explicit)
    ctx=build_strategy_context('compose.synthesize',explicit=explicit)
    stats=store.stats_for('compose.synthesize',strategy_context=ctx)
    assert stats['reliability']=='measured'
    assert stats['sample_size']==30
    assert stats['observed_success_rate_numerator']==10
    assert stats['observed_success_rate_denominator']==30
    assert stats['recovered_output_count']==20
    assert all(e['success'] is True for e in store.export_store()['entries'])


@pytest.mark.parametrize('archived', [None, [{'result_reference':'legacy diagnostic text'}], [{'result_reference':['legacy']}]])
def test_malformed_legacy_archive_is_a_diagnosable_failure_before_execution(tmp_path, archived):
    store, cid, first, second, state = prepare(tmp_path)
    record = store.get(cid)
    record['adaptive_replan'] = {'failed_attempts':archived}
    store._conv_path(cid).write_text(json.dumps(record))
    good = Model(json.dumps({'draft':'WORKING DRAFT\nComet station opens at 19:30 UTC. observer notes: confirmed'}))
    with pytest.raises(ContinuityError):
        execute(store, cid, second, state, good, 'exec_000000000000f006')
    assert good.calls == 0


def test_model_outage_with_rejected_host_fallback_remains_unknown_model_quality(tmp_path):
    store, cid, first, second, state = prepare(tmp_path)
    with pytest.raises(ContinuityError):
        execute(store, cid, second, state, Model(RuntimeError('local model unavailable')), 'exec_000000000000f007')
    store = ConversationStore(resolve_conversation_root(tmp_path))
    failed = store.get(cid)['task_steps'][1]
    assert failed['status'] == 'pending'
    assert failed['execution_status'] == 'failed'
    assert failed['last_failure_category'] == 'incorrect_result'
    entries = [e for e in store.outcome_store.export_store()['entries'] if e['capability']=='compose.synthesize']
    assert len(entries) == 1
    assert entries[0]['success'] is False
    assert entries[0]['generation']['model_failures'] == ['generation_failed','generation_failed']
    assert entries[0]['counts_toward_reliability'] is False
    stats = store.outcome_store.stats_for('compose.synthesize')
    assert stats['raw_entry_count'] == 1
    assert stats['sample_size'] == 0
