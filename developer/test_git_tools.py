"""Real Git regressions for ordinary branch changes and credential boundaries."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from coding import git
from repositories.github_app import AccessError
from developer.git_tools import Repositories, validate_checkout


class GitToolsTest(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory()
        self.root=Path(self.directory.name)
        self.repo=self.root/'aof-agent'
        self.repo.mkdir()
        self.remote='https://github.com/hitmakers-games/aof-agent.git'
        git.run(['init','-b','master'],self.repo)
        git.run(['config','user.name','Developer'],self.repo)
        git.run(['config','user.email','developer@example.invalid'],self.repo)
        git.run(['remote','add','origin',self.remote],self.repo)
        (self.repo/'source.txt').write_text('first\n')
        git.run(['add','source.txt'],self.repo)
        git.run(['commit','-m','Initial source'],self.repo)
        self.tools=Repositories.__new__(Repositories)
        self.tools.root=self.root
        self.tools.app=Mock()
        self.tools.records=self.root/'control.json'
        self.tools.records.write_text(json.dumps({'aof-agent':{'branch':'master','config':'legacy-checksum'}}))

    def tearDown(self):
        self.directory.cleanup()

    def test_installed_repository_uses_its_default_branch(self):
        self.tools.app.repositories.return_value = [
            {'name': name, 'default_branch': 'main', 'owner': {'login': owner}}
            for name, owner in [('new-repo', 'hitmakers-games'), ('unrelated', 'elsewhere'),
                                ('aof-front', 'hitmakers-games')]]
        listed = self.tools.execute('list')['repositories']
        self.assertEqual({r['name']: r['base'] for r in listed},
                         {'new-repo': 'main', 'aof-front': 'develop'})
        with self.assertRaisesRegex(ValueError, 'Checkout this repository'):
            self.tools.execute('create_pr', repository='new-repo')

    def test_native_branch_tracking_change_can_commit_and_push(self):
        git.run(['switch','-c','fix/group-bot-replies'],self.repo)
        git.run(['config','branch.fix/group-bot-replies.remote','origin'],self.repo)
        git.run(['config','branch.fix/group-bot-replies.merge','refs/heads/master'],self.repo)
        (self.repo/'source.txt').write_text('fixed\n')
        result=self.tools.execute('commit',repository='aof-agent',message='Fix reply handling')
        self.assertEqual(result['commit'],git.run(['rev-parse','HEAD'],self.repo))
        actual_run=git.run
        def no_network(args,*positional,**kwargs):
            if args[0]=='ls-remote':return 'published-head\trefs/heads/fix/group-bot-replies'
            if args[0]=='pull':return 'Up to date'
            return '' if args[0]=='push' else actual_run(args,*positional,**kwargs)
        with patch('developer.git_tools.git.run',side_effect=no_network) as run:
            published=self.tools.execute('push',repository='aof-agent')
        self.assertEqual(published['branch'],'fix/group-bot-replies')
        self.assertTrue(any(call.args[0][-1]=='HEAD:refs/heads/fix/group-bot-replies'
                            for call in run.call_args_list))
        operations=[call.args[0][0] for call in run.call_args_list]
        self.assertLess(operations.index('pull'),operations.index('push'))

    def test_pr_uses_published_head_and_recovers_after_lost_response(self):
        branch='fix/review'
        git.run(['switch','-c',branch],self.repo)
        actual_run=git.run
        head=git.run(['rev-parse','HEAD'],self.repo)
        remote_head='outdated'
        def local_run(args,*positional,**kwargs):
            if args[0]=='ls-remote':
                return remote_head+'\trefs/heads/'+branch
            return actual_run(args,*positional,**kwargs)

        app=self.tools.app
        pr={'html_url':'https://github.com/hitmakers-games/aof-agent/pull/1'}
        title='Fix review handling'
        args={'repository':'aof-agent','title':title,'deployment_reviewed':True}
        with patch('developer.git_tools.git.run',side_effect=local_run):
            with self.assertRaisesRegex(ValueError,'Push'):
                self.tools.execute('create_pr',**args)
            app.request.assert_not_called()
            remote_head=head
            app.request.side_effect=[[],pr,[pr]]
            first=self.tools.execute('create_pr',**args)
            again=self.tools.execute('create_pr',**args)
            self.assertTrue(first['pull_request_created'])
            self.assertFalse(again['pull_request_created'])
            self.assertEqual(first['pull_request_url'],again['pull_request_url'])
            lookup,create,retry=app.request.call_args_list
            self.assertEqual(lookup,retry)
            self.assertIn('head=hitmakers-games%3Afix%2Freview&base=master',lookup.args[0])
            self.assertEqual(create.args[2],{'head':branch,'base':'master','title':title})
            app.token.assert_called_with('aof-agent',permissions={'pull_requests':'write','contents':'read'})

            app.request.side_effect=[[],AccessError('response lost'),[pr]]
            self.assertEqual(self.tools.execute('create_pr',**args),again)

    def test_remote_redirection_and_executable_settings_are_blocked(self):
        for key,value in [('url.https://example.invalid/.insteadOf','https://github.com/'),
                          ('include.path','/tmp/untrusted-git-config'),
                          ('core.sshCommand','untrusted-command'),
                          ('filter.source.clean','untrusted-command')]:
            with self.subTest(key=key):
                git.run(['config',key,value],self.repo)
                with self.assertRaises(ValueError):
                    validate_checkout(self.repo,self.remote)
                git.run(['config','--unset',key],self.repo)
        git.run(['remote','set-url','origin','https://example.invalid/aof-agent.git'],self.repo)
        with self.assertRaises(ValueError):
            validate_checkout(self.repo,self.remote)

    def test_changed_author_preferences_do_not_freeze_the_checkout(self):
        git.run(['config','user.name','Updated Developer'],self.repo)
        validate_checkout(self.repo,self.remote)
        self.assertEqual(self.tools.execute('status',repository='aof-agent')['branch'],'master')


if __name__=='__main__':unittest.main()
