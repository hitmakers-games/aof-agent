"""One real pair of local Git trees, with no external GitHub or Jira writes."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from coding import git, queue
from developer import artifacts, delivery, preview
from gateway import buttons, decisions, jira_intake, work
from telegram.storage import connect, put


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = connect(self.root/'qa.sqlite')
        self.addCleanup(self.db.close)
        self.fields = {'summary':'Test feature', 'description':'Fix UI',
                       'assignee':{'accountId':'agent'},'status':{'statusCategory':{'key':'new'}}}
        issue = {'key':'AOF-3586','id':'123','fields':self.fields}
        self.jira = Mock(config={'accountId':'agent'})
        self.jira.execute.return_value = issue
        with self.db:
            jira_intake.reconcile(self.db,issue['key'],issue['id'],*jira_intake.scope(issue),True)
        item = self.item = queue.claim(self.db,jira=True)
        self.run_id = item['run_id']
        with self.db:
            put(self.db,'base:'+self.run_id,'develop')
        self.checks = {}
        for repo in delivery.CHECKS:
            p = self.root/repo
            p.mkdir()
            git.run(['init','-q','-b',item['issue_key']],p)
            git.run(['config','user.name','Test'],p)
            git.run(['config','user.email','qa@example.invalid'],p)
            git.run(['remote','add','origin','https://github.com/hitmakers-games/'+repo+'.git'],p)
            f = p/'.github/workflows/pr-checks.yml'
            f.parent.mkdir(parents=True)
            f.write_text('name: test')
            (p/'code').write_text('before')
            git.run(['add','.'],p)
            git.run(['commit','-qm','Initial'],p)
            self.checks[repo]=(git.run(['rev-parse','HEAD:.github/workflows/pr-checks.yml'],p),)
            artifacts.checkout(self.db,item['id'],repo,p)
        self.code = self.root/'aof-back/code'
        self.code.write_text('after')
        self.sources = delivery.snapshot(self.db,item)
        self.recorder = Mock(db=self.db,jira_run=self.run_id,root=self.root)
        self.recorder.media_dir = tmp
        self.links=[]

    def capture(self):
        with patch.object(preview,'exchange',side_effect=[b'ready',b'\x89PNG\r\n\x1a\n1',
                                                        b'\x89PNG\r\n\x1a\n2',b'\x1aE\xdf\xa3webm']):
            for step in (dict(action='build'),dict(action='open',viewport='desktop'),
                         dict(action='manual',hero='myth-dragon'),dict(action='finish')):
                preview.control(self.recorder,self.item,step)

    def test_exact_recorded_sources_and_an_interaction_are_required(self):
        with self.assertRaises(ValueError):
            delivery.proof(self.db,self.item)
        self.capture()
        self.assertEqual(delivery.proof(self.db,self.item),self.sources)
        self.code.write_text('different')
        with self.assertRaisesRegex(ValueError,'changed'):
            delivery.proof(self.db,self.item)
        self.assertEqual(git.run(['diff','--cached'],self.code.parent),'')

    def test_only_release_fixes_can_target_test(self):
        self.fields['description']='Target: test_en'
        self.assertEqual(delivery.target(self.fields),'develop')
        self.fields['status']['name']='RELEASE FIXING'
        self.assertEqual(delivery.target(self.fields),'test_en')
        self.fields['description']='Target: master'
        self.assertEqual(delivery.target(self.fields),'test')

    def test_publish_only_changed_repo_once_and_guard_reassignment(self):
        self.capture()
        pushed={}
        run=git.run
        def remote(args,*a,**kw):
            if args[0]=='ls-remote':
                name=args[2].split('/')[-1][:-4]
                return self.sources[name]['head']+'\trefs/heads/develop'+(
                    '\n'+pushed[name]+'\trefs/heads/AOF-3586' if name in pushed else '')
            if args[0]=='push':
                self.assertEqual(len(args),3)
                self.assertFalse(pushed)
                sha,ref=args[2].split(':')
                self.assertEqual(ref,'refs/heads/AOF-3586')
                self.assertEqual(run(['rev-parse',sha+'^{tree}'],self.code.parent),self.sources['aof-back']['tree'])
                pushed['aof-back']=sha
                return ''
            return run(args,*a,**kw)
        url='https://github.com/hitmakers-games/aof-back/pull/42'
        with patch.object(delivery,'Repositories') as ctor, patch.object(git,'run',side_effect=remote), \
                patch.dict(delivery.CHECKS,self.checks):
            repo=ctor.return_value
            repo.open_pr.return_value={'pull_request_url':url}
            repo.app.request.side_effect=lambda *a:{'head':{'sha':pushed['aof-back'],'ref':'AOF-3586'},
                                                    'state':'open','base':{'ref':'develop'}}
            def publish():
                delivery.publish(self.db,self.item,self.root,self.jira,self.links.append)
            with patch.dict(delivery.CHECKS, {'aof-back': ('0'*40,)}):
                with self.assertRaisesRegex(ValueError, 'Workflow triggers changed'):
                    publish()
            self.assertFalse(pushed)
            self.fields['assignee']['accountId']='other'
            with self.assertRaises(ValueError):
                publish()
            self.assertFalse(pushed)
            self.fields['assignee']['accountId']='agent'
            publish()
            publish()
            self.assertEqual(set(self.links),{url})
            self.assertEqual(set(pushed),{'aof-back'})

    def test_approval_preserves_checkout_and_requires_new_recording(self):
        from telegram import delivery as transport
        self.capture()
        with self.db:
            put(self.db,'owner',10)
        self.item['decision_scope'] = decisions.scope(self.fields, 'develop')
        proposal=dict(evidence='Test',impact='impact',proposal='change',tradeoff='cost')
        queue.finish(self.db,self.item,'awaiting_decision','Paused',proposal=proposal)
        api=Mock()
        api.call.return_value={'message_id':22}
        transport.deliver_one(self.db,api)
        yes=api.call.call_args.kwargs['reply_markup']['inline_keyboard'][0][0]
        with self.db:
            buttons.handle(self.db,10,yes['callback_data'],22)
        transport.deliver_one(self.db,api)
        self.item=queue.claim(self.db,jira=True)
        self.recorder.jira_run=self.run_id=self.item['run_id']
        with self.db:
            put(self.db,'base:'+self.run_id,'develop')
        self.assertEqual(delivery.snapshot(self.db,self.item),self.sources)
        with self.assertRaisesRegex(ValueError,'recording'):
            delivery.proof(self.db,self.item)
        self.deliver_verified('critical')

    def test_high_risk_hands_off_verified_links_without_approval(self):
        self.deliver_verified('high')

    def deliver_verified(self,level):
        from worker import background
        from developer.work_tools import execute
        from telegram.storage import put
        self.capture()
        url='https://github.com/hitmakers-games/aof-back/pull/42'
        with self.db:
            put(self.db,'owner',10)
        def publish(db,item,root,jira,record):
            self.assertEqual(delivery.proof(db,item),self.sources)
            record(url)
        response=json.dumps(dict(outcome='completed',risk=level,decision=None,summary='Fixed',tests=['Checked actual help panel'],limitations=[]))
        with patch.object(background,'connect',return_value=connect(self.root/'qa.sqlite')), \
                patch.object(background,'Jira',return_value=self.jira), patch.object(background,'workspace',return_value=self.root), \
                patch.object(background,'model_reply',return_value=response), patch.object(delivery,'enabled',return_value=True), \
                patch.object(delivery,'publish',side_effect=publish) as send:
            background.process(self.item)
        send.assert_called_once()
        status=execute(self.db,10,10,'status',reference='AOF-3586')
        self.assertEqual(status['state'],'ready_for_review')
        self.assertEqual(status['pull_requests'],[url])
        self.assertEqual(status['recording'],'http://localhost:8080/recording.webm')
        notice, actor, role = self.db.execute('SELECT text,chat_id,required_role FROM outbox WHERE delivered=0').fetchone()
        self.assertIn(url,notice)
        self.assertEqual((actor,role),(10,'admin'))

    def test_refuse_completed_report_when_game_was_never_built(self):
        from worker import background
        response=json.dumps(dict(outcome='completed',risk='high',decision=None,summary='Done',tests=['Unit tests passed'],limitations=[]))
        with patch.object(background,'connect',return_value=connect(self.root/'qa.sqlite')), \
                patch.object(background,'Jira',return_value=self.jira), patch.object(background,'workspace',return_value=self.root), \
                patch.object(background,'model_reply',return_value=response), patch.object(delivery,'enabled',return_value=True), \
                patch.object(delivery,'Repositories') as repositories:
            background.process(self.item)
        repositories.assert_not_called()
        saved=work.get(self.db,'AOF-3586')
        self.assertEqual(saved['state'],'blocked')
        self.assertIn('recording',saved['result'])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],0)
