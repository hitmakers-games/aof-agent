"""Checks for conversation privacy and repeated external writes."""
import tempfile
import unittest
from unittest.mock import Mock
from pathlib import Path

from developer.server import Developer
from developer.effects import once
from developer.kubernetes import Kubernetes, clean
from gateway import access
from telegram.history import read, record, chats
from telegram.storage import connect, put


class ToolsTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db = connect(str(Path(self.directory.name) / 'state.sqlite3'))
        with self.db:
            put(self.db, 'owner', 10)
            put(self.db, 'group:-20:enabled', 1)
            access.grant(self.db, 10, 11, 'developer')

    def tearDown(self):
        self.db.close()
        self.directory.cleanup()

    def message(self, chat, text, edited=False):
        message = {'chat': {'id': chat}, 'from': {'id': 10, 'first_name': 'Owner'},
                   'message_id': 1, 'date': 100, 'text': text}
        if edited:
            message['edit_date'] = 101
        with self.db:
            record(self.db, message)

    def test_unmentioned_group_message_and_edit_are_searchable(self):
        self.message(-20, 'first message')
        self.message(-20, 'updated message', edited=True)
        result = read(self.db, 10, -20, query='updated')
        self.assertEqual(len(result['messages']), 1)
        self.assertEqual(result['messages'][0]['text'], 'updated message')

    def test_private_history_cannot_be_disclosed_into_group(self):
        self.message(10, 'private information')
        with self.assertRaises(ValueError):
            read(self.db, 11, -20, chat_id=11)

    def test_other_users_private_history_is_denied(self):
        with self.assertRaises(ValueError):
            read(self.db, 11, 11, chat_id=10)

    def test_admin_can_find_and_read_other_retained_chats(self):
        self.message(11, 'requested conversation')
        self.assertIn(11, [item['chat_id'] for item in chats(self.db, 10, 10)['chats']])
        self.assertEqual(read(self.db, 10, 10, chat_id=11)['messages'][0]['text'], 'requested conversation')

    def test_history_can_be_paged_without_repeating_messages(self):
        self.message(-20, 'one')
        with self.db:
            record(self.db, {'chat': {'id': -20}, 'from': {'id': 10}, 'message_id': 2, 'text': 'two'})
        first = read(self.db, 10, -20, limit=1)
        second = read(self.db, 10, -20, limit=1, before_message_id=first['next_before_message_id'])
        self.assertEqual(first['messages'][0]['text'], 'two')
        self.assertEqual(second['messages'][0]['text'], 'one')

    def test_group_history_tool_finds_peer_bot_text(self):
        service = Developer.__new__(Developer)
        service.db, service.actor, service.chat, service.jira_run = self.db, 11, -20, None
        with self.db:
            record(self.db, {'chat': {'id': -20}, 'from': {'id': 42, 'is_bot': True, 'username': 'PeerBot'},
                             'message_id': 9, 'text': 'Earlier review'})
        result = service.call('telegram_history', {'query': 'review'})
        self.assertEqual(result['messages'][0]['sender'], '[bot] PeerBot')

    def test_group_scope_even_for_admin(self):
        service = Developer.__new__(Developer)
        service.db, service.actor, service.chat, service.jira_run = self.db, 10, -20, None
        for name, args in [('telegram_history', {'chat_id':11}), ('telegram_chats', {}),
                           ('settings',{'action':'pause'}), ('self_deploy',{'action':'start'}),
                           ('git',{'action':'checkout','repository':'aof-agent'}),
                           ('jira',{'action':'update'}), ('work',{'action':'start'})]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                service.call(name,args)

    def test_pr_action_uses_repository_publishing_roles(self):
        service = Developer.__new__(Developer)
        service.jira_run = None
        service.chat = 11
        service.db = self.db
        service.root = Path(self.directory.name)
        service.repositories = Mock(root=service.root)
        service.repositories.execute.return_value = {'pull_request_url': 'https://example.invalid/pull/1'}
        service.actor = 11
        args = {'action': 'create_pr', 'repository': 'aof-agent', 'title': 'Fix replies'}
        with self.assertRaisesRegex(ValueError, 'admin access'):
            service.call('git', args)
        service.repositories.execute.assert_not_called()
        args['repository'] = 'aof-front'
        self.assertEqual(service.call('git', args), service.repositories.execute.return_value)
        with self.db:
            access.grant(self.db, 10, 11, 'viewer')
        with self.assertRaisesRegex(ValueError, 'developer access'):
            service.call('git', args)
        service.repositories.execute.assert_called_once_with(**args)

    def test_viewer_browses_application_source_with_read_only_credentials(self):
        from unittest.mock import patch
        from developer import source
        with self.db:
            access.grant(self.db, 10, 11, 'viewer')
        service = Developer.__new__(Developer)
        service.jira_run = None
        service.chat = 11
        service.db, service.actor = self.db, 11
        with patch.object(source, 'GitHubApp') as github:
            app = github.return_value
            app.request.return_value = {'type':'file','encoding':'base64','path':'src/App.vue',
                                        'sha':'revision','content':'Zmlyc3QKc2Vjb25k'}
            self.assertEqual(service.call('source', {'repository':'aof-front','path':'App.vue','line':2})['text'], 'second')
            app.token.assert_called_once_with('aof-front')
            for repo, path in [('aof-agent', 'main.py'), ('aof-front', '../config.json')]:
                with self.assertRaises(ValueError):
                    service.call('source', {'repository':repo, 'path':path})
            self.assertEqual(app.request.call_count, 1)
        with self.assertRaises(ValueError):
            service.call('work', {'action':'start'})

    def test_retry_returns_saved_jira_result(self):
        calls = []
        def create():
            calls.append(True)
            return {'key': 'AOF-1'}
        self.assertEqual(once(self.db, 1, 'jira.create', {}, create), {'key': 'AOF-1'})
        self.assertEqual(once(self.db, 1, 'jira.create', {}, create), {'key': 'AOF-1'})
        self.assertEqual(len(calls), 1)

    def test_uncertain_write_is_not_repeated(self):
        def disconnected():
            raise OSError('Connection lost after sending request')
        with self.assertRaises(OSError):
            once(self.db, 2, 'jira.create', {}, disconnected)
        with self.assertRaises(ValueError):
            once(self.db, 2, 'jira.create', {}, lambda: {'key': 'AOF-2'})

    def test_host_access_is_rejected_and_secret_values_are_hidden(self):
        with self.assertRaises(ValueError):
            Kubernetes.safe_workload({'spec': {'volumes': [{'hostPath': {'path': '/'}}]}})
        self.assertNotIn('private-value', str(clean({'kind': 'Secret', 'data': {'token': 'private-value'}})))


if __name__ == '__main__':
    unittest.main()
