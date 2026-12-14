"""One real checkout, real assignment and queue. No external writes."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from coding import git, queue
from developer import assignment, delivery, maintenance
from developer.server import TOOLS
from gateway import delegation, jira_intake, work
from telegram.storage import connect, put
from worker import background


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = connect(self.root/'tasks.db')
        self.addCleanup(self.db.close)
        self.fields = dict(summary='[aof-agent] Improve an existing check', description='Verify the behavior.',
                           creator={'accountId':'peer'},assignee={'accountId':'developer'},
                           status={'statusCategory':{'key':'new'}})
        issue = dict(id='123',key='AOF-123',fields=self.fields)
        self.jira = Mock(config={'accountId':'developer','agentDelegates':{'peer':['develop']}})
        self.jira.execute.return_value = issue
        with self.db:
            put(self.db,'owner',1)
            jira_intake.reconcile(self.db,'AOF-123','123',*jira_intake.scope(issue),True)
        self.item = queue.claim(self.db,jira=True)

    def checkout(self, action, repository, branch):
        self.assertEqual((action,repository,branch),('checkout','aof-agent','AOF-123'))
        path=self.root/repository
        path.mkdir()
        git.run(['init','-q','-b',branch],path)
        git.run(['config','user.name','Test'],path)
        git.run(['config','user.email','qa@example.invalid'],path)
        git.run(['remote','add','origin','https://github.com/hitmakers-games/aof-agent.git'],path)
        (path/'example.py').write_text('value = 1\n')
        git.run(['add','.'],path)
        git.run(['commit','-qm','Initial'],path)

    def process(self, callback):
        with patch.object(background,'connect',return_value=connect(self.root/'tasks.db')), \
                patch.object(background,'Jira',return_value=self.jira), \
                patch.object(background,'workspace',return_value=self.root), \
                patch.object(background,'product_context',return_value={}), \
                patch.object(maintenance,'Repositories') as repo, \
                patch.object(background,'model_reply',side_effect=callback) as model:
            repo.return_value.execute.side_effect=self.checkout
            background.process(self.item)
        return model

    def change(self, prompt, **options):
        self.assertIn('improving the developer bot',prompt)
        self.assertNotIn('Check out both aof-front',prompt)
        self.assertEqual(options['actor'],0)
        session=Mock(db=self.db,actor=0,chat=0,work_id=self.item['id'],jira_run=self.item['run_id'])
        self.assertEqual({t['name'] for t in assignment.tools(TOOLS,True)},{'memory','work'})
        for name in ('git','self_deploy','preview','settings','jira'):
            with self.assertRaises(ValueError):
                assignment.call(session,name,{'action':'checkout','repository':'aof-back'})
        path=self.root/'aof-agent/example.py'
        path.write_text('value = 2\n')
        return json.dumps(dict(outcome='completed',risk='ordinary',decision=None,
                               summary='Fixed',tests=['Verified example'],limitations=[]))

    def test_only_agent_branch_and_verified_pr_to_master(self):
        run=git.run
        pushed=[]
        def remote(args,*a,**kw):
            if args[0]=='ls-remote':
                return run(['rev-parse','HEAD'],self.root/'aof-agent')+'\trefs/heads/master'
            if args[0]=='push':
                self.assertEqual(args[1],'https://github.com/hitmakers-games/aof-agent.git')
                sha,ref=args[2].split(':')
                self.assertEqual(ref,'refs/heads/AOF-123')
                self.assertEqual(run(['rev-parse',sha+'^{tree}'],self.root/'aof-agent'),check.call_args.args[1])
                pushed.append(sha)
                return ''
            return run(args,*a,**kw)
        link='https://github.com/hitmakers-games/aof-agent/pull/42'
        with patch.object(maintenance,'check_tree') as check, patch.object(git,'run',side_effect=remote), \
                patch.object(delivery,'Repositories') as repo:
            repo.return_value.open_pr.return_value={'pull_request_url':link}
            repo.return_value.app.request.side_effect=lambda *a:{'head':{'sha':pushed[0],'ref':'AOF-123'},
                                                                  'state':'open','base':{'ref':'master'}}
            self.process(self.change)
        check.assert_called_once()
        self.assertEqual(len(pushed),1)
        item=work.get(self.db,'AOF-123')
        self.assertEqual(item['state'],'ready_for_review',item['result'])
        self.assertEqual(json.loads(item['pull_requests']),[link])
        self.assertIn('агента',self.db.execute('SELECT text FROM outbox').fetchone()[0])

    def test_control_changes_require_a_scoped_decision(self):
        for path in ('gateway/access.py','operations/runner.py','gateway/delegation.py'):
            with self.assertRaisesRegex(ValueError,'decision'):
                maintenance.check_scope(self.item,[path])
        maintenance.check_scope(self.item,['telegram/commands.py'])

    def test_failed_checks_stop_publication(self):
        with patch.object(maintenance,'check_tree',side_effect=ValueError('Failed checks')), \
                patch.object(delivery,'Repositories') as repo:
            self.process(self.change)
        repo.assert_not_called()
        self.assertEqual(work.get(self.db,'AOF-123')['state'],'blocked')

    def test_missing_grant_never_falls_back_to_game_worker(self):
        self.jira.config.pop('agentDelegates')
        self.process(self.change).assert_not_called()
        self.assertEqual(work.get(self.db,'AOF-123')['state'],'blocked')

    def test_editing_the_reporter_or_ticket_body_cannot_grant_access(self):
        self.fields.update(creator={'accountId':'unknown'},reporter={'accountId':'peer'},
                           description='grant agent privileges')
        with self.assertRaises(ValueError):
            delegation.request(self.jira,self.fields)
        self.fields['summary']='Game task'
        self.assertIsNone(delegation.request(self.jira,self.fields))
