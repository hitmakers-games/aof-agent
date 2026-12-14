"""Automatic Jira attempts and private decisions through the real update handler."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from coding import queue
from developer import delivery, work_tools
from gateway import access, jira_intake, work
from telegram import delivery as transport, updates
from telegram.storage import connect
from worker import background, risk
from worker.run import TaskError


PROPOSAL = dict(evidence='После пересчёта у тестового игрока исчезла купленная награда.',
                impact='Покупатели могут лишиться награды и потребовать возврат.',
                proposal='Предлагаю сохранить прежние награды и изменить только новые покупки.',
                tradeoff='У старых и новых покупателей будут разные награды.')


class DecisionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = connect(self.root/'tasks.db')
        self.addCleanup(self.db.close)
        self.issue = {'key':'AOF-123','id':'123','fields':{'summary':'Change rewards',
                      'description':'Revise pack contents','assignee':{'accountId':'agent'},
                      'status':{'statusCategory':{'key':'new'}}}}
        self.jira = Mock(config={'accountId':'agent'})
        self.jira.execute.return_value = self.issue
        self.api = Mock()
        self.api.call.return_value = {'message_id':42}
        self.update = 0
        with self.db:
            access.configure_admin(self.db,'10')
            access.grant(self.db,10,20,'developer')
        self.reconcile()

    def reconcile(self):
        with self.db:
            jira_intake.reconcile(self.db,'AOF-123','123',*jira_intake.scope(self.issue),True)

    def task(self):
        return work.get(self.db,'AOF-123')

    def attempt(self, proposal=PROPOSAL):
        item=queue.claim(self.db,jira=True)
        self.assertTrue(jira_intake.automatic(item))
        response=json.dumps(dict(outcome='blocked' if proposal else 'completed', summary='Reviewed',
                                 tests=['Inspected persisted balance'], limitations=[],
                                 risk='critical',decision=proposal))
        def model(prompt,**options):
            self.prompt=prompt
            self.assertIn('decision',options['output_schema']['required'])
            self.assertIn('product revision',prompt)
            if proposal:
                self.assertIsNone(options['review_qa'](response))
            return response
        with patch.object(background,'connect',return_value=connect(self.root/'tasks.db')), \
                patch.object(background,'Jira',return_value=self.jira), \
                patch.object(background,'workspace',return_value=self.root), \
                patch.object(background.agent_memory,'read',return_value={'text':'product revision','sha':'abc'}), \
                patch.object(background,'model_reply',side_effect=model), \
                patch.object(delivery,'enabled',return_value=True), patch.object(delivery,'Repositories') as remote:
            background.process(item)
        remote.assert_not_called()
        return item

    def request(self):
        item=self.attempt()
        self.assertEqual(self.task()['state'],'awaiting_decision')
        self.assertTrue(transport.deliver_one(self.db,self.api))
        msg=self.api.call.call_args.kwargs
        self.assertEqual(msg['chat_id'],10)
        for text in PROPOSAL.values():
            self.assertIn(text,msg['text'])
        self.buttons=msg['reply_markup']['inline_keyboard'][0]
        return item

    def click(self, choice=0, actor=10, message=42, group=False):
        self.update+=1
        chat={'id':-10,'type':'group'} if group else {'id':actor,'type':'private'}
        return updates.handle_update(self.db,{'update_id':self.update,'callback_query':{
            'id':str(self.update),'from':{'id':actor},'message':{'chat':chat,'message_id':message},
            'data':self.buttons[choice]['callback_data']}})

    def test_owner_resumes_same_jira_item_but_cannot_waive_game_proof(self):
        first=self.request()
        queue.recover(self.db)
        self.reconcile()
        self.click(actor=20)
        self.click(message=43)
        self.click(group=True)
        with self.db:
            self.assertEqual(work.approve(self.db,20,'AOF-123'),'awaiting_decision')
            self.assertEqual(work_tools.execute(self.db,20,20,'start',reference='AOF-123',
                             description='override')['state'],'awaiting_decision')
        self.assertIsNone(queue.claim(self.db,jira=True))
        self.click()
        self.click()
        self.click(1)
        self.assertEqual(self.task()['state'],'queued')
        self.assertIsNone(queue.claim(self.db))
        second=self.attempt(None)
        self.assertEqual(first['id'],second['id'])
        self.assertNotEqual(first['run_id'],second['run_id'])
        self.assertIn('"approved_proposal": {',self.prompt)
        self.assertEqual(self.task()['state'],'blocked')
        self.assertIn('No code changes',self.task()['result'])
        with self.db:
            retry=work_tools.execute(self.db,20,20,'start',reference='AOF-123')
        self.assertEqual(retry['state'],'queued')
        self.attempt(None)
        self.assertIn('"approved_proposal": {',self.prompt)
        self.assertEqual(self.task()['state'],'blocked')

    def test_returned_assignment_loses_previous_authority(self):
        self.request()
        self.click()
        with self.db:
            work.withdraw(self.db,'AOF-123')
        self.reconcile()
        self.attempt()
        self.assertIn('"approved_proposal": null',self.prompt)
        self.assertEqual(self.task()['state'],'awaiting_decision')

    def test_cancellation_cannot_convert_pending_scope_to_manual_work(self):
        self.request()
        with self.db:
            work_tools.execute(self.db,20,20,'cancel',reference='AOF-123')
        with self.assertRaises(ValueError), self.db:
            work_tools.execute(self.db,20,20,'start',reference='AOF-123')
        self.click()
        self.assertIsNone(queue.claim(self.db,jira=True))

    def test_rejection_holds_until_jira_scope_changes(self):
        self.request()
        self.click(1)
        self.click()
        self.reconcile()
        self.assertEqual(self.task()['state'],'declined')
        self.assertIsNone(queue.claim(self.db,jira=True))
        self.issue['fields']['summary']='Revised proposal'
        self.reconcile()
        self.assertEqual(self.task()['state'],'queued')

    def test_pending_decision_frees_worker_and_stale_request_is_not_delivered(self):
        self.attempt()
        with self.db:
            jira_intake.reconcile(self.db,'AOF-222','222','Next issue','Other work',work.revision('Next issue','Other work'),True)
        self.assertEqual(queue.claim(self.db,jira=True)['issue_key'],'AOF-222')
        self.issue['fields']['description']='Revised target'
        self.reconcile()
        transport.deliver_one(self.db,self.api)
        self.api.call.assert_not_called()

    def test_withdrawal_invalidates_both_buttons(self):
        self.request()
        with self.db:
            work.withdraw(self.db,'AOF-123')
        self.click()
        self.assertFalse(self.task()['assigned'])
        self.assertIsNone(queue.claim(self.db,jira=True))

    def test_new_jira_evidence_cannot_reuse_old_approval(self):
        self.request()
        self.click()
        self.issue['fields']['comment']={'comments':[{'body':'A new condition'}]}
        self.attempt(None)
        self.assertIn('"approved_proposal": null',self.prompt)
        self.assertEqual(self.task()['state'],'failed')

    def test_expired_button_can_be_refreshed_in_private(self):
        self.request()
        with self.db:
            self.db.execute('UPDATE callback_tokens SET expires_at=0')
        self.click()
        self.assertEqual(self.task()['state'],'awaiting_decision')
        self.update+=1
        updates.handle_update(self.db,{'update_id':self.update,'message':{'text':'/status AOF-123',
            'chat':{'id':10,'type':'private'},'from':{'id':10}}})
        transport.deliver_one(self.db,self.api)
        self.assertEqual(self.api.call.call_args.args[0],'editMessageText')
        self.buttons=self.api.call.call_args.kwargs['reply_markup']['inline_keyboard'][0]
        self.click()
        self.assertEqual(self.task()['state'],'queued')

    def test_missing_or_unsafe_decision_fails_closed(self):
        for proposal in (None, {}, dict(PROPOSAL,impact='secret=abc'),dict(PROPOSAL,proposal='')):
            with self.assertRaises(TaskError):
                risk.parse(json.dumps(dict(outcome='completed',risk='critical',decision=proposal,
                           summary='ok',tests=['ok'],limitations=[])),None)
