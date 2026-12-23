"""Assignment-driven work with a real disposable queue and synthetic Jira pages."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from coding import git, queue
from developer.server import Developer
from gateway import jira_intake, work
from telegram.storage import connect, put
from worker import background


def issue(number=1, summary='Fix labels'):
    return {'id':str(number), 'key':f'AOF-{number}', 'fields':{
        'summary':summary, 'assignee':{'accountId':'assigned-service'},
        'status':{'statusCategory':{'key':'new'}},
        'description':{'type':'doc','content':[{'type':'paragraph','content':[
            {'type':'text','text':'Align the buttons'}]}]},
        'comment':{'comments':[{'body':'Also on mobile'}]}}}


class IntakeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root/'queue.db'
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        self.jira = Mock(config={'projectKey':'AOF','accountId':'assigned-service'})
        self.jira.execute.return_value = issue()

    def poll(self, *issues, auto=True):
        self.jira.request.return_value = {'issues':list(issues), 'isLast':True}
        jira_intake.poll(self.db, self.jira, auto)

    def start(self):
        self.poll(issue())
        return queue.claim(self.db, jira=True)

    def item(self):
        return work.get(self.db, 'AOF-1')

    def test_sandbox_startup_retries_once_under_the_same_jira_assignment(self):
        error = ('error creating thread: failed to load AGENTS.md instructions for environment '
                 '`local`: fs sandbox helper failed with status exit status: 1')
        item = self.start()
        queue.finish(self.db, item, 'failed', error)
        self.poll(issue(), auto=False)
        self.assertEqual(self.item()['state'], 'failed')
        self.poll(issue())
        self.poll(issue())
        retry = queue.claim(self.db, jira=True)
        self.assertEqual((retry['id'], retry['attempt']), (item['id'], 2))
        self.assertTrue(jira_intake.automatic(retry))
        queue.finish(self.db, retry, 'failed', error)
        self.poll(issue())
        self.assertIsNone(queue.claim(self.db, jira=True))

    def test_no_replay_after_failure_during_execution(self):
        item = self.start()
        queue.finish(self.db, item, 'failed', 'fs sandbox helper failed during testing')
        self.poll(issue())
        self.assertEqual(self.item()['state'], 'failed')

    def test_existing_assignment_and_restart_need_no_telegram_identity(self):
        self.poll(issue(), auto=False)
        self.assertEqual(self.item()['state'], 'awaiting_approval')
        self.poll(issue())
        self.poll(issue())
        self.assertIsNone(self.item()['approved_by'])
        self.assertIsNone(queue.claim(self.db))  # legacy publisher cannot take the job
        other = connect(self.path)
        self.addCleanup(other.close)
        item = queue.claim(other, jira=True)
        self.assertEqual(item['issue_key'], 'AOF-1')
        self.assertIsNone(queue.claim(self.db, jira=True))
        queue.finish(other, item, 'ready_for_review', 'Verified')
        self.poll(issue())
        self.assertIsNone(queue.claim(self.db, jira=True))
        self.assertEqual(self.db.execute('SELECT count(*) FROM coding_runs').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM outbox').fetchone()[0], 0)

    def test_partial_or_malformed_search_does_not_withdraw_work(self):
        item = self.start()
        self.jira.request.side_effect = [{'issues':[], 'nextPageToken':'p2'}, OSError('offline')]
        with self.assertRaises(OSError):
            jira_intake.poll(self.db, self.jira, True)
        self.jira.request.side_effect = [{'issues':[], 'isLast':False}]
        with self.assertRaises(ValueError):
            jira_intake.poll(self.db, self.jira, True)
        self.assertFalse(queue.cancelled(self.db,item))
        self.jira.request.side_effect = [{'issues':[issue(2)],'nextPageToken':'p2'},
                                         {'issues':[issue()],'isLast':True}]
        jira_intake.poll(self.db,self.jira,True)
        self.assertFalse(queue.cancelled(self.db,item))
        self.assertEqual(work.get(self.db,'AOF-2')['state'],'queued')

    def test_reassignment_drains_old_attempt_and_rejects_late_result(self):
        item = self.start()
        self.poll(issue(2))
        self.assertTrue(queue.cancelled(self.db,item))
        self.assertIsNone(queue.claim(self.db,jira=True))
        queue.finish(self.db,item,'ready_for_review','old')
        self.assertEqual(self.item()['state'],'cancelled')
        self.poll(issue())
        new = queue.claim(self.db,jira=True)
        self.assertEqual(new['attempt'],2)
        queue.finish(self.db,item,'ready_for_review','late')
        self.assertEqual(self.item()['state'],'running')

    def test_revision_change_requeues_once_after_cancellation(self):
        item = self.start()
        changed = issue(summary='Fix labels in settings')
        self.poll(changed)
        self.assertTrue(queue.cancelled(self.db,item))
        queue.finish(self.db,item,'cancelled','stopped')
        self.poll(changed)
        self.assertEqual(queue.claim(self.db,jira=True)['title'],changed['fields']['summary'])

    def test_manual_holds_pause_and_explicit_disable_win(self):
        self.poll(issue())
        for key,value in [('paused',1),('coding_enabled',0)]:
            with self.db: put(self.db,key,value)
            self.assertIsNone(queue.claim(self.db,jira=True))
            with self.db: put(self.db,key,1-value)
        with self.db:
            put(self.db,'owner',10)
            work.hold(self.db,10,'AOF-1')
        self.poll(issue(summary='New requirements'))
        self.assertIsNone(queue.claim(self.db,jira=True))
        self.assertEqual(self.item()['state'],'held')

    def test_stale_search_never_starts_model(self):
        item = self.start()
        self.jira.execute.return_value['fields']['assignee'] = None
        with patch.object(background,'connect',return_value=connect(self.path)), \
                patch.object(background,'Jira',return_value=self.jira), patch.object(background,'model_reply') as model:
            background.process(item)
        model.assert_not_called()
        self.assertEqual(self.item()['state'],'awaiting_approval')

    def test_worker_stages_real_local_diff_and_uses_only_assignment_tools(self):
        item = self.start()
        root = self.root/'aof-front'
        root.mkdir()
        git.run(['init','-q'],root)
        git.run(['remote','add','origin','https://github.com/hitmakers-games/aof-front.git'],root)
        git.run(['-c','user.name=Test','-c','user.email=test@example.invalid','commit','-qm','Initial','--allow-empty'],root)
        service = Developer.__new__(Developer)
        service.db, service.actor, service.chat = self.db, 0, 0
        service.work_id, service.jira_run = item['id'], item['run_id']
        service.repositories, service.root = Mock(), self.root
        service.repositories.execute.return_value = {'path':str(root)}
        def implement(prompt, **options):
            self.assertIn('AOF-1',prompt)
            self.assertIn('Also on mobile',prompt)
            self.assertEqual(options['jira_run'],item['run_id'])
            for name,args in [('git',{'action':'push','repository':'aof-front'}),
                              ('git',{'action':'checkout','repository':'aof-agent'}),
                              ('self_deploy',{'action':'start'}), ('telegram_history',{}),
                              ('jira',{'action':'comment'}), ('work',{'action':'start'})]:
                with self.assertRaises(ValueError):
                    service.call(name,args)
            service.call('git',{'action':'checkout','repository':'aof-front'})
            service.repositories.execute.assert_called_once_with('checkout',repository='aof-front',branch='AOF-1')
            (root/'label.txt').write_text('aligned')
            self.assertEqual((root/'label.txt').read_text(),'aligned')
            return json.dumps({'outcome':'completed','summary':'Changed','tests':['Read aligned label'],'limitations':[]})
        with patch.object(background,'connect',return_value=connect(self.path)), \
                patch.object(background,'Jira',return_value=self.jira), patch.object(background,'workspace',return_value=self.root), \
                patch.object(background,'model_reply',side_effect=implement):
            background.process(item)
        self.assertEqual(self.item()['state'],'ready_for_review')
        self.assertIn('Read aligned label',self.item()['result'])
        with self.assertRaises(ValueError):
            service.call('git',{'action':'status','repository':'aof-front'})

    def test_local_recovery_is_bounded_and_stops_before_uncertain_push(self):
        item = self.start()
        queue.checkpoint(self.db, item, queue.LOCAL_GAME)
        queue.recover(self.db)
        retry = queue.claim(self.db, jira=True)
        self.assertEqual(retry['id'], item['id'])
        queue.checkpoint(self.db, retry, queue.LOCAL_GAME)
        queue.recover(self.db)
        self.assertEqual(self.item()['state'], 'interrupted')
        self.poll(issue(), issue(2))
        second = queue.claim(self.db, jira=True)
        queue.checkpoint(self.db, second, 'Publishing verified changes')
        queue.recover(self.db)
        self.assertEqual(work.get(self.db, 'AOF-2')['state'], 'interrupted')
        self.assertIsNone(queue.claim(self.db, jira=True))

    def test_interrupted_run_is_preserved_instead_of_replayed(self):
        item = self.start()
        self.assertTrue(item)
        queue.recover(self.db)
        self.poll(issue())
        self.assertEqual(self.item()['state'], 'interrupted')
        self.assertIsNone(queue.claim(self.db,jira=True))

    def test_jira_outage_after_verification_only_retries_the_read(self):
        item = self.start()
        self.jira.execute.side_effect = [issue(), OSError('timeout'), issue()]
        response = json.dumps({'outcome':'completed','summary':'Changed','tests':['Labels aligned'],'limitations':[]})
        with patch.object(background,'connect',return_value=connect(self.path)), \
                patch.object(background,'Jira',return_value=self.jira), patch.object(background,'workspace',return_value=self.root), \
                patch('worker.outcome.artifacts.inspect',return_value=[{'committed':False,'changed_files':1}]), \
                patch.object(background,'model_reply',return_value=response) as model:
            background.process(item)
            self.assertEqual(self.item()['state'], 'checking_jira')
            queue.recover(self.db)
            self.assertIsNone(queue.claim(self.db,jira=True))
            self.poll(issue())
            self.assertEqual(self.item()['state'], 'ready_for_review')
            self.assertEqual(self.item()['result'], 'Changed\nLabels aligned')
            self.assertEqual(self.item()['attempt'], 1)
            model.assert_called_once()

    def test_withdrawal_during_jira_confirmation_cannot_release_the_old_result(self):
        item = self.start()
        queue.finish(self.db,item,'checking_jira','old result')
        def reassign(*args, **kwargs):
            self.poll()
            return issue()
        self.jira.execute.side_effect = reassign
        self.poll(issue())
        self.assertEqual(self.item()['state'], 'cancelled')
        self.assertFalse(self.item()['assigned'])

    def test_preview_links_only_follow_the_verified_attempt(self):
        from developer.work_tools import execute
        from gateway import access
        item = self.start()
        with self.db:
            put(self.db,'owner',10)
            access.grant(self.db,10,11,'viewer')
        session = Developer.__new__(Developer)
        session.db, session.actor, session.chat = self.db, 0, 0
        session.work_id, session.jira_run = item['id'], item['run_id']
        url = 'https://preview-' + item['run_id'] + '.example.invalid/'
        with patch('developer.preview.capture', return_value={'preview':url}):
            session.call('preview', {'action':'finish'})
        self.assertNotIn(url, work.describe(self.db,10,'AOF-1'))
        queue.finish(self.db,item,'ready_for_review','Verified')
        status = execute(self.db,10,10,'status',reference='AOF-1')
        self.assertEqual(status['recording'],url+'recording.webm')
        self.assertNotIn('preview',execute(self.db,11,11,'status',reference='AOF-1'))
        self.poll(issue(summary='Revised'))
        with self.assertRaises(ValueError):
            session.call('preview', {'action':'snapshot'})
        later = queue.claim(self.db,jira=True)
        queue.finish(self.db,later,'ready_for_review','Verified')
        self.assertNotIn('preview',execute(self.db,10,10,'status',reference='AOF-1'))

    def test_telegram_followup_cannot_replace_running_assignment_or_delivery(self):
        from developer.work_tools import execute
        from telegram.storage import setting
        item = self.start()
        with self.db:
            put(self.db,'owner',10)
            result=execute(self.db,10,10,'start',reference='AOF-1',delivery='published')
        self.assertTrue(result['existing'])
        self.assertEqual(setting(self.db,'work-delivery:'+item['id']), 'changes')
        self.assertTrue(jira_intake.automatic(self.item()))

    def test_unrelated_assignment_never_inherits_a_telegram_admin_session(self):
        from developer.session import config
        item=self.start()
        with patch('developer.session.workspace',return_value=self.root):
            _, args=config(0,0,item['id'],item['id'],role='jira',jira_run=item['run_id'])
            self.assertIn('permissions.developer.network.enabled=false',args)
            rules = next(s for s in args if s.startswith('permissions.developer.filesystem='))
            self.assertIn('"/workspace"="deny"',rules)
            self.assertNotIn('.terraform-adoption',rules)
            _, admin = config(10,10,role='admin')
            self.assertTrue(any('"/workspace/.terraform-adoption"="deny"' in s for s in admin))
            self.assertTrue(any('AOF_MCP_JIRA_RUN' in s and item['run_id'] in s for s in args))
            with self.assertRaises(ValueError):
                config(10,10,item['id'],item['id'],role='jira',jira_run=item['run_id'])
