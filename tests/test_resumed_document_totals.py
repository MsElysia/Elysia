"""Offline task restart and folder grant tests using real bound steps."""
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


class ResumedTotals(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        if 'project_guardian' not in sys.modules:
            modules = patch.dict(sys.modules)
            modules.start()
            self.addCleanup(modules.stop)
            package = types.ModuleType('project_guardian')
            package.__path__ = [str(root / 'project_guardian')]
            sys.modules['project_guardian'] = package
        from project_guardian.conversation_continuity import ConversationStore
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / 'sources'
        self.folder.mkdir()
        self.root = Path(tmp.name) / 'conversations'
        store = ConversationStore(self.root)
        self.cid = store.create(objective='Plan an event')['conversation_id']
        names = ['Travel', 'Lodging', 'Total']
        record = store.commit_operator_task_state(
            self.cid, expected_revision=0, outstanding_steps=names,
            next_safe_action=names[0])['conversation']
        ids = [s['step_id'] for s in record['task_steps']]
        for i, name in enumerate(names):
            if i < 2:
                amount = ('120', '80')[i]
                (self.folder / (name + '.txt')).write_text(name + ' USD ' + amount)
                capability = 'local.documents.search'
                args = {'query': name, 'required_substring': amount}
            else:
                capability = 'compose.aggregate_usd'
                args = {'source_step_ids': ids[:2], 'component_labels': names[:2]}
            bound = store.bind_operator_step(
                self.cid, step_id=ids[i], expected_revision=record['checkpoint_revision'],
                capability=capability, arguments=args)['conversation']
            record = store.execute_verified_bound_step(
                self.cid, step_id=ids[i], expected_revision=bound['checkpoint_revision'],
                authorize_documents_search=i < 2, documents_folder=str(self.folder) if i < 2 else None,
                authorize_compose_aggregate=i == 2, authorize_record_completion=True)['conversation']
        self.store = ConversationStore(self.root)
        self.record = self.store.get(self.cid)
        self.assertEqual(self.record['estimate_bundle']['subtotal_usd'], '200.00')

    def view(self, folder=None, authorized=True):
        return self.store.chat_summaries(
            self.cid, authorize_documents_search=authorized,
            documents_folder=str(folder or self.folder))['estimate_bundle']

    def test_external_edit_and_restore(self):
        self.assertEqual(self.view()['subtotal_usd'], '200.00')
        travel = self.folder / 'Travel.txt'
        travel.write_text('Travel USD 150')
        self.assertEqual(self.view(), {'stale': True})
        self.assertEqual(self.store.get(self.cid), self.record)
        travel.unlink()
        self.assertEqual(self.view(), {'stale': True})
        travel.write_text('Travel USD 120')
        self.assertEqual(self.view()['subtotal_usd'], '200.00')

    def test_grant_is_not_inherited(self):
        self.assertEqual(self.view()['subtotal_usd'], '200.00')
        with patch('project_guardian.local_documents_search.folder_fingerprint',
                   side_effect=AssertionError('unauthorized read')):
            self.assertEqual(self.view(authorized=False), {'stale': True})
            self.assertEqual(self.view(authorized=1), {'stale': True})
        self.assertEqual(self.view(self.root), {'stale': True})
        self.assertEqual(self.store.get(self.cid), self.record)

    def test_transitive_draft_and_missing_dependency(self):
        steps = self.record['task_steps']
        aggregate = steps[-1]
        draft_id = 'exec_' + 'a' * 16
        steps.append(dict(aggregate, step_id='step_' + 'b' * 12,
                          capability='estimate.draft', execution_receipt_id=draft_id,
                          arguments={'assemble_step_id': aggregate['step_id']},
                          result_reference={'execution_id': draft_id, 'stale': False}))
        self.record['estimate_draft'] = {'execution_id': draft_id, 'text': 'Total 200.00'}
        with patch.object(self.store, 'get', return_value=self.record):
            def draft():
                return self.store.chat_summaries(
                    self.cid, authorize_documents_search=True,
                    documents_folder=str(self.folder))['estimate_draft']
            self.assertEqual(draft()['text'], 'Total 200.00')
            (self.folder / 'Travel.txt').write_text('Travel USD 150')
            self.assertEqual(draft(), {'stale': True})
            aggregate['arguments'] = {}
            self.assertEqual(draft(), {'stale': True})

    def test_incomplete_or_truncated_evidence(self):
        with patch.object(self.store, 'get', return_value=self.record):
            ref = self.record['task_steps'][0]['result_reference']
            ref['match_count'] += 1
            self.assertEqual(self.view(), {'stale': True})
            ref['match_count'] -= 1
            ref['excerpts'][0]['excerpt'] = 'Travel'
            self.assertEqual(self.view(), {'stale': True})


if __name__ == '__main__':
    unittest.main()
