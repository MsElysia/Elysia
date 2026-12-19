from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


LABOR = 'calculator.labor'
TOTAL = 'compose.aggregate_usd'
SEARCH = 'local.documents.search'
GOAL = 'Calculate event staffing'
EVALUATION = {'met': False, 'reason': 'Missing inputs', 'replanning_recommended': True}


def step(outcome, *parents, capability=LABOR):
    return dict(capability=capability, expected_outcome=outcome, depends_on=list(parents))


def twins(parent=1):
    return [step('Same'), step('Same'), step('Next', parent), step('Last', 2)]


class PlanPrerequisites(unittest.TestCase):
    def setUp(self):
        if 'project_guardian' not in sys.modules:
            modules = patch.dict(sys.modules)
            modules.start()
            self.addCleanup(modules.stop)
            package = types.ModuleType('project_guardian')
            package.__path__ = [str(Path(__file__).resolve().parents[1] / 'project_guardian')]
            sys.modules['project_guardian'] = package
        from project_guardian import capability_composition, conversation_continuity
        self.composition = capability_composition
        self.continuity = conversation_continuity
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'conversations'
        self.cid = self.store().create(objective=GOAL)['conversation_id']

    def store(self):
        return self.continuity.ConversationStore(self.root)

    def record(self):
        return self.store().get(self.cid)

    def snapshot(self):
        return self.record(), self.store().get_checkpoint(self.cid)

    def change(self, method, revision=None, **kwargs):
        if revision is None:
            revision = self.record()['checkpoint_revision']
        return getattr(self.store(), method)(self.cid, expected_revision=revision, **kwargs)

    def commit(self, steps, revision=None):
        labels = self.composition.map_validated_plan_to_outstanding_steps({'steps': steps})
        return self.change('commit_operator_task_state', revision, outstanding_steps=labels,
                           validated_steps=steps, next_safe_action=labels[0])

    def replan(self, steps, revision=None):
        plan = self.composition.validate_replan_proposal(
            {'steps': steps}, original_objective=GOAL, evaluation=EVALUATION,
            available_capabilities=self.composition.list_composable_capabilities())
        return self.change('apply_validated_replan', revision, validated_plan=plan,
                           evaluation=EVALUATION)

    def bind(self, sid, hours=1):
        self.change('bind_operator_step', step_id=sid, capability=LABOR,
                    arguments=dict(hourly_rate_usd='10', painters=1, days=1, hours_per_day=hours))

    def execute(self, sid):
        return self.change('execute_verified_bound_step', step_id=sid, authorize_calculator=True,
                           authorize_compose_aggregate=True, authorize_record_completion=True)

    def blocked(self, action, *args, **kwargs):
        before = self.snapshot()
        with self.assertRaises(self.continuity.ContinuityError):
            action(*args, **kwargs)
        self.assertEqual(self.snapshot(), before)

    def ready(self):
        selected = self.composition.first_ready_pending_step(self.record()['task_steps'])
        return selected and selected['step_id']

    def check_retry(self, apply):
        apply(twins(), 0)
        before = self.snapshot()
        self.assertTrue(apply(twins(), 0)['idempotent'])
        with self.assertRaises(self.continuity.StaleTaskEditError):
            apply(twins(0), 0)
        self.assertEqual(self.snapshot(), before)

    def test_plan_retry_compares_edges(self):
        self.check_retry(self.commit)

    def test_replan_retry_compares_edges(self):
        self.check_retry(self.replan)

    def test_reordered_twins_keep_identity_across_restart_and_reopen(self):
        self.commit(twins())
        ids = [s['step_id'] for s in self.record()['task_steps']]
        first, source, child, last = ids
        self.assertEqual(len(set(ids)), 4)
        self.assertTrue(all(s['capability'] is None for s in self.record()['task_steps']))
        for hours, sid in enumerate(ids, 1):
            self.bind(sid, hours)
        labels = self.record()['outstanding_steps']
        self.change('commit_operator_task_state', outstanding_steps=labels[2:] + labels[:2])
        rec, checkpoint = self.snapshot()
        steps = rec['task_steps']
        self.assertEqual(steps, checkpoint['task_steps'])
        self.assertEqual([s['step_id'] for s in steps], [child, last, first, source])
        self.assertEqual([s['planned_capability'] for s in steps], [LABOR] * 4)
        self.assertEqual([s['prerequisite_step_ids'] for s in steps], [[source], [child], [], []])
        self.assertEqual(self.ready(), first)
        receipt = self.execute(first)['receipt']
        self.assertEqual(receipt['result'], '10')
        retry = dict(revision=rec['checkpoint_revision'], execution_id=receipt['execution_id'],
                     authorize_calculator=True, authorize_record_completion=True)
        self.assertTrue(self.change('execute_verified_bound_step', step_id=first, **retry)['idempotent'])
        self.blocked(self.change, 'execute_verified_bound_step', step_id=child, **retry)
        self.assertEqual(self.ready(), source)
        with patch('project_guardian.local_memory_chat.calculate_local') as calculate:
            self.blocked(self.execute, child)
            calculate.assert_not_called()
        self.blocked(self.change, 'complete_operator_step', step_id=child)
        for hours, sid in enumerate(ids[1:], 2):
            self.assertEqual(self.ready(), sid)
            self.assertEqual(self.execute(sid)['receipt']['result'], str(hours * 10))
        completed = {s['step_id']: s for s in self.record()['task_steps']}
        self.change('reopen_operator_step', step_id=source)
        reopened = {s['step_id']: s for s in self.record()['task_steps']}
        self.assertEqual(reopened[first], completed[first])
        for sid in ids[1:]:
            self.assertEqual(reopened[sid]['status'], 'pending')
            self.assertTrue(reopened[sid]['result_reference']['stale'])
            self.assertEqual(reopened[sid]['execution_receipt_id'], completed[sid]['execution_receipt_id'])
        self.assertEqual(self.ready(), source)
        self.blocked(self.execute, last)

    def test_failed_search_and_manual_completion_cannot_supply_evidence(self):
        self.replan([step('Find quote', capability=SEARCH), step('Cost', 0)])
        source, child = [s['step_id'] for s in self.record()['task_steps']]
        self.change('bind_operator_step', step_id=source, capability=SEARCH, arguments={'query': 'quote'})
        self.bind(child)
        folder = self.root.parent / 'empty'
        folder.mkdir()
        with self.assertRaisesRegex(self.continuity.ContinuityError, 'evidence criteria unmet'):
            self.change('execute_verified_bound_step', step_id=source, documents_folder=str(folder),
                        authorize_documents_search=True, authorize_record_completion=True)
        self.assertEqual(self.record()['task_steps'][0]['verification_status'], 'failed')
        self.blocked(self.execute, child)
        self.change('complete_operator_step', step_id=source)
        self.assertIsNone(self.ready())
        self.blocked(self.execute, child)
        self.blocked(self.change, 'complete_operator_step', step_id=child)

    def test_retained_completed_step_and_mixed_dependencies(self):
        self.change('commit_operator_task_state', outstanding_steps=['Old labor', 'Replace'])
        old = self.record()['task_steps'][0]['step_id']
        self.bind(old)
        self.execute(old)
        self.replan([step('New'), step('Total', 0, capability=TOTAL), step('Final', 1)])
        retained, source, total, last = [s['step_id'] for s in self.record()['task_steps']]
        self.assertEqual(retained, old)
        self.bind(source, 2)
        self.bind(last, 3)
        self.blocked(self.change, 'bind_operator_step', step_id=total, capability=TOTAL,
                     arguments={'source_step_ids': [last]})
        self.change('bind_operator_step', step_id=total, capability=TOTAL,
                    arguments={'source_step_ids': [old]})
        self.blocked(self.execute, total)
        for sid in (source, total, last):
            self.assertTrue(self.execute(sid)['verified'])
        self.change('reopen_operator_step', step_id=old)
        steps = self.record()['task_steps']
        self.assertEqual([s['status'] for s in steps], ['pending', 'completed', 'pending', 'pending'])
        self.assertTrue(steps[-1]['result_reference']['stale'])


if __name__ == '__main__':
    unittest.main()
